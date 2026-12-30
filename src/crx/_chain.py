"""JSON-RPC client and checked transaction sender.

Reprs and errors never show the RPC URL, which can hold a key. urllib3 DEBUG logs still show its path.
On the gateway RPC, each call is sent and authenticated like a REST call.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from time import time as wall
from typing import TYPE_CHECKING, Any, Callable

import requests
from eth_abi import decode
from eth_abi.exceptions import DecodingError
from eth_utils import keccak, to_checksum_address

from ._http import debug_hooks
from .errors import BadAnswer, CrxError, NetworkError, RateLimited, SendUnknown, ServerError, TxFailed, clean

if TYPE_CHECKING:
    from ._http import Gateway

try:
    import fcntl
except ImportError:  # Windows: TxLog writes without a lock
    fcntl = None  # type: ignore[assignment]

REVERTS = {
    keccak(text=n + "()")[:4]: n
    for n in (
        "NotWhitelisted DepositsClosed ZeroAmount DepositBelowMinimum NotAdmin SeatNotSeeded AmountOverflow "
        "NotFunded DuplicateArm DeadlinePassed DeadlineTooFar BadSignature StopDepositsUndrained "
        "HardPaused BadTerms BadArmKind EnvelopeTooLong"
    ).split()
}


class RpcError(Exception):
    """The node answered with an error object."""

    def __init__(self, error: Any) -> None:
        super().__init__(clean(error))
        self.error = error


ERROR_STRING = bytes.fromhex("08c379a0")  # Error(string)
PANIC = bytes.fromhex("4e487b71")  # Panic(uint256)


def revert_name(error: Any) -> str:
    """Return the revert reason: the ``Error(string)`` text, a panic code, a CRX error name or the selector."""
    if not isinstance(error, dict):
        return clean(error, 120)
    data = error.get("data")
    data = data.get("data") if isinstance(data, dict) else data
    if isinstance(data, str) and len(data) >= 10:
        try:
            sel = bytes.fromhex(data[2:10])
        except ValueError:
            return clean(data[:10])
        try:
            body = bytes.fromhex(data[10:])
            if sel == ERROR_STRING:
                text = clean(decode(["string"], body)[0], 160).strip()
                if text:
                    return text
            elif sel == PANIC:
                return f"panic 0x{decode(['uint256'], body)[0]:02x}"
        except (DecodingError, ValueError, OverflowError):
            pass
        return REVERTS.get(sel, clean(data[:10]))
    return clean(error.get("message", "a revert"), 120)


GATEWAY_PATH = "/rpc"  # the gateway's chain call route
POLL_S = 2.0  # seconds between nonce reads and between receipt reads
GATEWAY_POLL_S = 4.0  # the same pause on the gateway RPC
RATE_WAIT_MAX = 60  # longest Retry-After, in seconds, the gateway RPC waits before its one resend


class Rpc:
    """JSON-RPC client. With ``gateway``, calls go to its ``/rpc`` route as signed gateway calls."""

    def __init__(
        self, url: str, session: requests.Session, timeout: float = 20, gateway: Gateway | None = None,
    ) -> None:
        self._url = url
        self._session = session
        self._timeout = timeout
        self._gw = gateway
        self.poll_s = GATEWAY_POLL_S if gateway is not None else POLL_S

    @property
    def on_gateway(self) -> bool:
        """True when calls go to the gateway's ``/rpc`` route."""
        return self._gw is not None

    def __repr__(self) -> str:
        return "Rpc(<url hidden>)"

    def __getstate__(self) -> object:
        raise TypeError("the RPC URL can hold a key; an Rpc cannot be pickled or copied")

    def _refusal(self, r: requests.Response, method: str) -> CrxError:
        e = self._gw.error_of(r, self._gw.host)
        e.details.setdefault("method", method)
        return e

    def _post_gateway(self, method: str, call: dict) -> requests.Response:
        """Send ``call`` to the gateway RPC and return its 200 answer. Raise the typed error of any other status.

        On a 429, wait Retry-After once (up to ``RATE_WAIT_MAX`` s) and send the call again. A send that answers
        503 ``service_restarting`` does not go again: the node may hold it, and its hash tracks it.
        """
        resend = method != "eth_sendRawTransaction"
        r = self._gw.raw_request("POST", GATEWAY_PATH, body=call, timeout=self._timeout, resend=resend)
        if r.status_code == 429:
            e = self._refusal(r, method)
            pause = e.retry_after if isinstance(e, RateLimited) else None
            if pause is None or pause > RATE_WAIT_MAX:
                raise e
            self._gw.sleep(pause)
            r = self._gw.raw_request("POST", GATEWAY_PATH, body=call, timeout=self._timeout, resend=resend)
        if r.status_code != 200:
            raise self._refusal(r, method)
        return r

    def __call__(self, method: str, *params: Any) -> Any:
        err: Exception | None = None
        r = body = None
        # A random id makes each signed body unique, also across processes on one key.
        call = {"jsonrpc": "2.0", "id": 1 + secrets.randbelow(2**31 - 1), "method": method, "params": list(params)}
        if self._gw is not None:
            r = self._post_gateway(method, call)
        else:
            try:
                r = self._session.post(self._url, timeout=self._timeout, json=call, **debug_hooks(self._session))
            except requests.RequestException as e:
                err = NetworkError(f"the RPC did not answer ({type(e).__name__})")
        if err is None and r.status_code >= 500:
            # A 5xx comes from a proxy or a failed node, not from a JSON-RPC answer.
            err = BadAnswer(f"the RPC answered HTTP {r.status_code}")
        if err is None:
            try:
                body = r.json()
            except ValueError:  # requests' JSONDecodeError is a ValueError
                err = BadAnswer("the RPC sent an answer that is not JSON")
        if err is not None:
            # Raised outside the except block: no context carries the URL.
            raise err
        if not isinstance(body, dict):
            raise BadAnswer("the RPC sent an answer that is not an object")
        if "error" in body:
            raise RpcError(body["error"])
        if "result" not in body:
            raise BadAnswer("the RPC answer has no result")
        return body["result"]

    def int(self, method: str, *params: Any) -> int:
        v = self(method, *params)
        try:
            return int(v, 16)
        except (TypeError, ValueError):
            raise BadAnswer(f"the RPC sent a {method} answer that is not a number") from None


TIP_FLOOR = 10**8  # minimum priority fee in wei (0.1 gwei)
WAIT_S = 300  # seconds send_tx waits for a receipt
STUCK_S = 60  # seconds a pending tx gets to mine before send_tx replaces it or stops
KEEP = 100  # rows TxLog keeps


def bump(x: int) -> int:
    """Return 1.125 x, rounded up: above the 10% raise a node requires of a replacement fee."""
    return -(-x * 9 // 8)


def fees(rpc: Rpc, old: dict[str, int] | None = None) -> dict[str, int]:
    """Return the fee fields of a tx, raised above ``old`` when it replaces a pending tx."""
    block = rpc("eth_getBlockByNumber", "latest", False)
    base = block.get("baseFeePerGas") if isinstance(block, dict) else None
    if base is None:
        price = rpc.int("eth_gasPrice") * 5 // 4
        return {"gasPrice": max(price, bump(old["tip"]), bump(old["cap"])) if old else price}
    try:
        base = int(base, 16)
    except (TypeError, ValueError):
        raise BadAnswer("the RPC sent a baseFeePerGas that is not a number") from None
    if base < 0:
        raise BadAnswer("the RPC sent a baseFeePerGas below 0")
    try:
        tip = rpc.int("eth_maxPriorityFeePerGas")
    except RpcError:
        tip = 0
    tip = max(tip, TIP_FLOOR)
    if not old:
        return {"type": 2, "maxFeePerGas": 2 * base + tip, "maxPriorityFeePerGas": tip}
    tip = max(tip, bump(old["tip"]))
    return {"type": 2, "maxFeePerGas": max(2 * base + tip, bump(old["cap"])), "maxPriorityFeePerGas": tip}


LOG_WARNING = "CRX cannot use the transaction log. Pending transactions may only be tracked until this process exits."
_log_warned = False
_log_lock = threading.RLock()
# Clients sharing a log can recover a send even when its file is unavailable.
_recent: dict[tuple[Path, str], tuple[dict, bool]] = {}


def _warn_log() -> None:
    global _log_warned
    with _log_lock:
        if _log_warned:
            return
        _log_warned = True
    try:
        print(LOG_WARNING, file=sys.stderr)
    except (OSError, ValueError):
        pass


class TxLog:
    """Local JSON record (mode 600) of the txs this SDK sent. It holds no key material."""

    def __init__(self, path: str | os.PathLike, *, own_dir: bool = False) -> None:
        self.path = Path(path).expanduser()
        self.own_dir = own_dir

    def _read(self) -> list[dict]:
        try:
            rows = json.loads(self.path.read_text())
        except FileNotFoundError:
            return []
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError("Invalid transaction log")
        return rows

    def rows(self) -> list[dict]:
        try:
            rows = self._read()
        except (OSError, ValueError, RecursionError):
            _warn_log()
            rows = []
        with _log_lock:
            recent = {h: None if refused else r for (path, h), (r, refused) in _recent.items()
                      if path == self.path}
        return [r for r in rows if str(r.get("hash")) not in recent] + [r for r in recent.values() if r is not None]

    def at(self, chain_id: int, sender: str, nonce: int) -> list[dict]:
        """Return the rows of ``sender`` at ``nonce`` on ``chain_id``, oldest first."""
        return [r for r in self.rows() if r.get("chain_id") == chain_id and r.get("nonce") == nonce
                and str(r.get("from", "")).lower() == sender.lower()]

    def matching(self, chain_id: int, sender: str, to: str, data: str) -> list[dict]:
        return [r for r in self.rows() if r.get("chain_id") == chain_id and isinstance(r.get("nonce"), int)
                and str(r.get("from", "")).lower() == sender.lower()
                and str(r.get("to", "")).lower() == to.lower() and str(r.get("data", "")).lower() == data.lower()
                and isinstance(r.get("hash"), str)]

    def add(self, row: dict, *, refused: bool = False) -> None:
        """Record a send before submission or remove a refused attempt under the same lock."""
        with _log_lock:
            # Keep recent nonces per wallet. A concurrent caller can still be reading an earlier count.
            for key, (old, _) in list(_recent.items()):
                if (key[0] == self.path and old["chain_id"] == row["chain_id"]
                        and old["from"].lower() == row["from"].lower() and old["nonce"] <= row["nonce"] - KEEP):
                    del _recent[key]
            _recent[self.path, row["hash"]] = (row, refused)
        try:
            self._save(row, refused)
        except (OSError, ValueError, RecursionError):
            _warn_log()

    def _save(self, row: dict, refused: bool) -> None:
        folder = self.path.parent
        made = not folder.is_dir()
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(folder / f"{self.path.name}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            st = folder.stat()
            if ((self.own_dir or made) and hasattr(os, "getuid") and st.st_uid == os.getuid()
                    and st.st_mode & 0o777 != 0o700):
                os.chmod(folder, 0o700)
        except OSError:
            pass
        tmp = folder / f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            if fcntl is not None:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            rows = self._read()
            if refused:
                rows = [r for r in rows if r != row]
            else:
                rows.append(row)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                if hasattr(os, "fchmod"):
                    os.fchmod(f.fileno(), 0o600)
                json.dump(rows[-KEEP:], f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        finally:
            os.close(lock)  # releases the flock


UNKNOWN_LINE = "Status unknown; check this transaction before you send again."


def receipt_status(receipt: Any) -> int | None:
    """Return 1 for a tx that succeeded, 0 for one that reverted, None for no readable status."""
    if not isinstance(receipt, dict):
        return None
    try:
        v = int(receipt.get("status"), 16)
    except (TypeError, ValueError):
        return None
    return v if v in (0, 1) else None


def underpriced(error: Any) -> bool:
    """Return True when the node refused a tx as an underpriced replacement."""
    m = str(error.get("message") if isinstance(error, dict) else error).lower()
    return "replace" in m and "underpriced" in m


def is_pending(rpc: Rpc, sender: str, nonce: int, tx: Any) -> bool:
    """Return True when the node holds ``tx`` from ``sender`` at ``nonce`` and has not mined it."""
    if not isinstance(tx, str):
        return False
    try:
        t = rpc("eth_getTransactionByHash", tx)
        return (isinstance(t, dict) and t.get("blockNumber") is None
                and str(t["from"]).lower() == sender.lower() and int(t["nonce"], 16) == nonce)
    except (RpcError, NetworkError, BadAnswer, KeyError, TypeError, ValueError):
        return False


def own(rpc: Rpc, rows: list[dict], sender: str, nonce: int) -> tuple[dict[str, int], int] | None:
    """Return fees and send time only for a matching tx still pending at this nonce."""
    for r in reversed(rows):
        try:
            if "maxFeePerGas" in r:
                old = {"tip": int(r["maxPriorityFeePerGas"]), "cap": int(r["maxFeePerGas"])}
            else:
                old = {"tip": int(r["gasPrice"]), "cap": int(r["gasPrice"])}
            sent = int(r["time"])
        except (KeyError, TypeError, ValueError):
            continue
        if min(old.values()) >= 0 and is_pending(rpc, sender, nonce, r.get("hash")):
            return old, sent
    return None


def landed(rpc: Rpc, what: str, hashes: list[str]) -> str | None:
    """Only one transaction at this nonce can have a receipt."""
    for h in reversed(hashes):
        try:
            receipt = rpc("eth_getTransactionReceipt", h)
        except (RpcError, CrxError):
            continue
        status = receipt_status(receipt)
        if status is not None and str(receipt.get("transactionHash", h)).lower() == h.lower():
            return h if status == 1 else None
    raise SendUnknown(f"{what} tx {hashes[-1]}. {UNKNOWN_LINE}",
                      details={"step": what, "tx": hashes[-1], "txs": hashes})


def slot(
    rpc: Rpc, log: TxLog | None, chain_id: int, sender: str, to: str, data: str, what: str,
    sleep: Callable[[float], None], held: int | None = None, prior: list[str] | None = None, *, probe: bool = False,
) -> str | tuple[int, dict[str, int] | None, list[str], bool]:
    """Return the mined hash or (nonce, old fees, replaced hashes, waited) for the next tx.

    A pending tx at the next nonce, or at ``held``, gets ``STUCK_S`` to mine. After that, the SDK replaces
    only its own tx with the same ``to`` and ``data``. Any other raises ``TxFailed`` and nothing is sent.
    """
    if probe and (log is None or not log.matching(chain_id, sender, to, data)):
        return 0, None, [], False
    deadline = None
    floor = held
    watching: dict[int, list[str]] = {held: list(prior)} if held is not None and prior else {}
    while True:
        latest = rpc.int("eth_getTransactionCount", sender, "latest")
        pending = rpc.int("eth_getTransactionCount", sender, "pending")
        free = pending <= latest and latest != held
        if floor is None and free and not probe:
            return pending, None, [], False
        if floor is None:
            floor = latest
        rows = log.matching(chain_id, sender, to, data) if log is not None else []
        for row in rows:
            n = row["nonce"]
            if n >= floor and (probe or n < max(latest, pending) or n == held or n in watching):
                hashes = watching.setdefault(n, [])
                if row["hash"] not in hashes:
                    hashes.append(row["hash"])
        # A pending count can lag behind the recorded deposit. Poll once before starting an approval.
        if probe and watching and deadline is None:
            free = False
        # A single block can consume several pending nonces.
        for n in sorted(watching):
            if n < latest or free:
                mined = landed(rpc, what, watching.pop(n))
                if mined is not None:
                    return mined
        floor = latest
        if free or (probe and not watching):
            return pending, None, [], True
        hashes = watching.get(latest, [])
        hit = None if probe else own(rpc, [r for r in rows if r["nonce"] == latest], sender, latest)
        if hit is not None and wall() - hit[1] >= STUCK_S:
            return latest, hit[0], hashes, deadline is not None
        if deadline is None:
            deadline = time.monotonic() + STUCK_S
        elif time.monotonic() >= deadline:
            if hit is not None:
                return latest, hit[0], hashes, True
            raise TxFailed(f"{what} not sent: a transaction from this wallet is pending at nonce {latest}; "
                           "it must confirm before this step can be sent.", details={"step": what, "nonce": latest})
        sleep(getattr(rpc, "poll_s", POLL_S))


def send_tx(
    rpc: Rpc,
    account: Any,
    chain_id: int,
    what: str,
    to: str,
    data: str,
    *,
    gas: int | None = None,
    wait_s: float = WAIT_S,
    sleep: Callable[[float], None] = time.sleep,
    log: TxLog | None = None,
) -> str:
    """Simulate, sign and send a tx, then return the hash of the first receipt with status 1.

    Raise ``TxFailed`` when the tx would revert, is refused or reverts. Raise ``SendUnknown`` when no
    receipt arrives within ``wait_s``. Its ``details['txs']`` lists every hash that can still be mined.
    """
    sender = account.address
    chain_id = int(chain_id)
    call = {"from": sender, "to": to, "data": data}

    def check() -> int:
        try:
            rpc("eth_call", call, "latest")
            return gas if gas is not None else rpc.int("eth_estimateGas", call) * 12 // 10
        except RpcError as e:
            raise TxFailed(f"{what} would revert: {revert_name(e.error)}; nothing sent", details={"step": what}) from None

    limit = check()
    held = None
    prior = []
    for attempt in (1, 2):
        result = slot(rpc, log, chain_id, sender, to, data, what, sleep, held, prior)
        if isinstance(result, str):
            return result
        nonce, old, replaced, waited = result
        if waited:
            limit = check()  # the chain moved while the send waited
        fee = fees(rpc, old)
        signed = account.sign_transaction(
            {
                "chainId": chain_id,
                "nonce": nonce,
                "to": to_checksum_address(to),
                "data": data,
                "value": 0,
                "gas": int(limit),
                **fee,
            }
        )
        raw = "0x" + bytes(signed.raw_transaction).hex()
        if log is not None:
            row = {"chain_id": chain_id, "from": sender, "nonce": nonce, "hash": "0x" + bytes(signed.hash).hex(),
                   "to": to_checksum_address(to), "data": data, **fee, "time": int(wall())}
            prior = [r["hash"] for r in log.matching(chain_id, sender, to, data) if r["nonce"] == nonce]
            log.add(row)
        try:
            tx = rpc("eth_sendRawTransaction", raw)
        except RpcError as e:
            if log is not None and row["hash"] not in prior and "already known" not in str(e.error).lower():
                log.add(row, refused=True)
            if not underpriced(e.error):
                raise TxFailed(f"{what} not sent: {clean(e.error, 160)}", details={"step": what}) from None
            if old is not None:
                raise TxFailed(f"{what} not sent: the replacement at nonce {nonce} was refused by the node.",
                               details={"step": what, "nonce": nonce}) from None
            if attempt == 2:
                raise TxFailed(f"{what} not sent: a transaction from this wallet is pending at nonce {nonce}; "
                               "it must confirm before this step can be sent.",
                               details={"step": what, "nonce": nonce}) from None
            held = nonce
            continue
        except (NetworkError, BadAnswer, ServerError):
            # The node may hold the tx without an answer, so track it by its own hash.
            tx = "0x" + bytes(signed.hash).hex()
        break
    watch = [tx] + [h for h in replaced if h.lower() != str(tx).lower()]
    deadline = time.monotonic() + wait_s
    while True:
        for h in watch:
            try:
                receipt = rpc("eth_getTransactionReceipt", h)
            except (RpcError, NetworkError, BadAnswer, ServerError):
                receipt = None
            except CrxError as e:
                # The gateway refused the read; the tx can still be mined.
                raise SendUnknown(f"{what} tx {tx}. {UNKNOWN_LINE} {e}",
                                  details={"step": what, "tx": tx, "txs": watch, "cause": e.code}) from None
            mined = receipt_status(receipt)
            if mined == 1:
                return h
            if mined == 0:
                raise TxFailed(f"{what} tx {h} reverted", details={"step": what, "tx": h})
        if time.monotonic() > deadline:
            raise SendUnknown(f"{what} tx {tx}. {UNKNOWN_LINE}", details={"step": what, "tx": tx, "txs": watch})
        sleep(getattr(rpc, "poll_s", POLL_S))
