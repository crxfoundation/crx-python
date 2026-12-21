"""Accept the account's test requests: ``python -m crx.test_request_worker --help``."""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import stat
import sys
from pathlib import Path

from .client import Client
from . import _maker
from . import _pq
from ._test_requests import MARKETS, compact, validate, word
from .errors import BadAnswer, BadRequest, ConfigError, CrxError
from .models import Trade

log = logging.getLogger("crx.test_requests")

TERMINAL = ("settled", "expired", "cancelled")  # RFQ statuses that never trade again
DONE_FILE = "test-requests-done.json"
DONE_KEEP = 1000
QUIET_MS = 60_000  # an opened request past its expiry is read once a minute
ENV_PQ_SEED_FILE = "CRX_PQ_SEED_FILE"  # the ML-DSA-65 seed of the post-quantum sign-in part
SEED_LEN = 32
SEED_FILE_MAX = 2 * SEED_LEN + 1  # 64 hex digits and one newline


def seed_of(raw: bytes) -> bytes | None:
    """Return the 32-byte seed a seed file holds: 64 hex digits with at most one final newline
    (``openssl rand -hex 32``), or 32 raw bytes. None for anything else."""
    text = raw[:-1] if raw.endswith(b"\n") else raw
    if len(text) == 2 * SEED_LEN and all(c in b"0123456789abcdefABCDEF" for c in text):
        return bytes.fromhex(text.decode())
    return raw if len(raw) == SEED_LEN else None


def pq_signer_of_seed_file(path: str | os.PathLike) -> _pq.PqSigner:
    """Return the ML-DSA-65 signer of the seed file at ``path``: a regular file with no group or other mode bit
    (0600 or 0400) that holds the seed as 64 hex digits (one final newline allowed) or as 32 raw bytes. Raise
    ConfigError naming the path and the fault, never the content. A FIFO or device is refused at once: the open
    does not block (O_NONBLOCK) and the file type is checked before any read."""
    name = os.fspath(path)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as e:
        raise ConfigError(f"{ENV_PQ_SEED_FILE} {name}: cannot be read ({e.strerror})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"{ENV_PQ_SEED_FILE} {name}: not a regular file")
        if os.name == "posix" and st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ConfigError(f"{ENV_PQ_SEED_FILE} {name}: mode {stat.S_IMODE(st.st_mode):03o} lets others read it: "
                              "chmod 600")
        raw = b""
        while len(raw) <= SEED_FILE_MAX:
            chunk = os.read(fd, SEED_FILE_MAX + 1 - len(raw))
            if not chunk:
                break
            raw += chunk
    finally:
        os.close(fd)
    seed = seed_of(raw)
    size = f"{len(raw)} bytes or more" if len(raw) > SEED_FILE_MAX else f"{len(raw)} bytes"
    raw = b""
    if seed is None:
        raise ConfigError(f"{ENV_PQ_SEED_FILE} {name}: {size}; the seed is 64 hex digits (one final newline "
                          f"allowed) or {SEED_LEN} bytes")
    signer = _pq.PqSigner(_pq.mldsa().MLDSA65PrivateKey.from_seed_bytes(seed))
    seed = b""
    return signer


def attach_pq(client: Client, env: dict) -> None:
    """With ``CRX_PQ_SEED_FILE`` in ``env``, add the post-quantum part (``x-crx-pq-sig``) to each signed call of
    ``client``. Unset or empty: the calls stay as they are. Bind the key first (``--bind-pq-days``): the gateway
    refuses a part whose key it does not hold."""
    path = (env.get(ENV_PQ_SEED_FILE) or "").strip()
    if path:
        client._gw.pq = pq_signer_of_seed_file(path)


def bind_pq(client: Client, days: int) -> dict:
    """Bind the client's post-quantum key to its wallet for ``days`` days (1 to 366): ``POST /v1/pq-keys``. Return
    the gateway's answer. Nothing else is called."""
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= _pq.BINDING_DAYS_MAX:
        raise ConfigError(f"--bind-pq-days is 1 to {_pq.BINDING_DAYS_MAX}")
    if client._gw.pq is None:
        raise ConfigError(f"--bind-pq-days needs {ENV_PQ_SEED_FILE}")
    return client.bind_pq_key(int(client._clock()) + days * 86_400)


class TestRequestWorker:
    """Accept the marked test requests of a dedicated taker client.

    Each scan reads the account's event history from the start and acts on each RFQ's current status.
    A new accept passes the gateway's accept check, then signs like any trade. The scan does not wait for
    the trade status, and a trade with no answer does not stop the accept of another request. An accepted
    request is posted again, unsigned, until it ends; one whose trade was refused ends. An opened request
    is read again from its expiry, then once a minute. Ended requests go to ``test-requests-done.json``
    in the client state directory, and later scans skip them.

    Args:
        client: A taker client for a dedicated account.
        poll: Seconds between scans, from 1 to 60. Default 2.
        max_pages: The most ``/trades`` pages one scan reads, from 1 to 1000. Default 100.
    """

    def __init__(self, client: Client, *, poll: float = 2, max_pages: int = 100):
        if isinstance(poll, bool) or not isinstance(poll, (int, float)) or not math.isfinite(poll) or not 1 <= poll <= 60:
            raise BadRequest("poll must be from 1 to 60 seconds")
        if type(max_pages) is not int or not 1 <= max_pages <= 1000:
            raise BadRequest("max_pages must be from 1 to 1000")
        client._need_seat()
        self.client, self.poll, self.max_pages = client, float(poll), max_pages
        self._done_path = client._state_dir / DONE_FILE
        self._done = self._load_done()
        self._said: dict[str, str] = {}
        # Opened requests and the time (unix ms) of their next read: rfq_id -> time.
        self._quiet: dict[str, int] = {}

    def _load_done(self) -> list[str]:
        try:
            rows = json.loads(self._done_path.read_text())
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            log.warning("test request done list %s is unreadable; starting empty", self._done_path)
            return []
        return [r for r in rows if word(r)] if isinstance(rows, list) else []

    def _mark_done(self, rid: str) -> None:
        """Add ``rid`` to the done list and write it atomically. On a failed write, keep it in memory only."""
        self._done = [r for r in self._done if r != rid][-(DONE_KEEP - 1):] + [rid]
        tmp = self._done_path.with_name(f"{DONE_FILE}.{os.getpid()}.tmp")
        try:
            self._done_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self._done, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._done_path)
        except OSError:
            log.warning("test request %s: done list not written; kept for this run", rid)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _say(self, rid: str, line: str) -> None:
        """Log a refusal for ``rid`` only when it differs from the last one."""
        if self._said.get(rid) != line:
            self._said[rid] = line
            log.warning("test request %s: %s", rid, line)

    def run_once(self) -> list[Trade]:
        """Scan once, and accept or resume each request. Return the trades signed in this scan.

        Raises:
            BadAnswer: The event history is longer than ``max_pages``.
        """
        c = self.client
        cursor, seen, found, pace = 0, set(), [], _maker.Pace(c)
        for _ in range(self.max_pages):
            rows, cursor = _maker._page(c, cursor, pace)
            for event in rows:
                if not isinstance(event, dict) or event.get("type") != "rfq.opened":
                    continue
                d = event.get("data")
                try:
                    validate(d, c.chain_key, c._clock(), maker=False, event=True, historical_event=True)
                except BadAnswer:
                    continue
                rid = d["rfq_id"]
                if rid in seen or rid in self._done:
                    continue
                seen.add(rid)
                found.append(d)
            if len(rows) < _maker.PAGE:
                break
        else:
            raise BadAnswer("the test request event history exceeds max_pages")
        results, now_ms = [], c._clock() * 1000
        for d in found:
            rid = d["rfq_id"]
            if now_ms < self._quiet.get(rid, 0):
                continue
            try:
                trade = self._accept(d)
                self._said.pop(rid, None)
                if trade is not None:
                    results.append(trade)
            except CrxError as e:
                self._say(rid, f"{e.code}: {e}")
        return results

    def _accept(self, event: dict) -> Trade | None:
        c, rid = self.client, event["rfq_id"]
        view = c._gw.request("GET", f"/rfqs/{rid}")
        if isinstance(view, dict) and view.get("rfq_id") == rid and view.get("status") in TERMINAL:
            log.info("test request %s: %s", rid, view["status"])
            self._mark_done(rid)
            return None
        validate(view, c.chain_key, c._clock(), maker=False, allow_accepted=True)
        for key in ("rfq_id", "pair", "client_rfq_id", "expiry", "closes_at", "request_expires_at", "taker_ref",
                    "quote_expiry_max"):
            if view.get(key) != event.get(key):
                raise BadAnswer("the test request changed after its opening event")
        if view["status"] == "accepted" and view.get("trade_status") == "refused":
            log.info("test request %s: trade refused", rid)
            self._mark_done(rid)
            return None
        if view["status"] == "accepted":
            self._recover(view)
            return None
        if view["status"] == "opened":
            # Read again from the expiry, then once a minute until the trade settles.
            self._quiet[rid] = max(view["expiry"], int(c._clock() * 1000) + QUIET_MS)
            return None
        if view.get("trade_status") not in (None, ""):
            return None
        if not word(view.get("leg_id")):
            raise BadAnswer("the test request has no acceptance leg")
        current = c._pick(view, rid)
        if current is None:
            return None
        qid = current.get("quote_id")
        if not word(qid):
            raise BadAnswer("the test quote has no quote id")
        check = c._gw.request("GET", f"/rfqs/{rid}/accept-check", query={"quote_id": qid})
        if (check.get("ok") is not True or check.get("rfq_id") != rid or check.get("quote_id") != qid
                or not isinstance(check.get("trade_template"), dict)):
            raise BadAnswer("the test quote did not pass the acceptance check")
        terms = dict(view, pair=MARKETS[compact(view["pair"])], side="buy", premium_bps=0)
        quote = c._quote_of(terms, dict(current, trade_template=check["trade_template"]))
        if not quote.rate.is_finite() or quote.rate <= 0:
            raise BadAnswer("the test quote rate is invalid")
        return c._accept(quote, 0.0, hold=False)

    def _recover(self, view: dict) -> None:
        """Ask the gateway to submit the stored accept. Sign nothing."""
        if view.get("trade_status") not in (None, "", "pending", "sending"):
            return
        quote = view.get("quote")
        if (not isinstance(quote, dict) or quote.get("status") != "accepted"
                or not word(quote.get("quote_id"))):
            raise BadAnswer("the test request has no accepted quote")
        rid, qid = view["rfq_id"], quote["quote_id"]
        answer = self.client._gw.request("POST", f"/rfqs/{rid}/accept", body={"quote_id": qid})
        if answer.get("rfq_id") != rid or answer.get("quote_id") != qid:
            raise BadAnswer("the test request recovery returned different identifiers")

    def run(self, *, duration: float = 60) -> None:
        """Scan every ``poll`` seconds until ``duration`` ends.

        Args:
            duration: Seconds to run, above 0. Default 60.
        """
        if (isinstance(duration, bool) or not isinstance(duration, (int, float))
                or not math.isfinite(duration) or duration <= 0):
            raise BadRequest("duration must be a positive number of seconds")
        c = self.client
        end = c._clock() + duration
        while c._clock() < end:
            try:
                self.run_once()
            except _maker.TRANSIENT as e:
                log.warning("test request scan: %s", e.code)
            left = end - c._clock()
            if left > 0:
                c._sleep(min(self.poll, left))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Accept dedicated CRX test requests on Ethereum mainnet.",
        epilog="CRX_RPC is optional: it replaces the gateway's /rpc route for the Ethereum connection.",
    )
    parser.add_argument("--enable", action="store_true",
                        help="Enable test request acceptance. Required unless --bind-pq-days is given.")
    parser.add_argument("--key-file", required=True, help="Dedicated taker key file.")
    parser.add_argument("--state-dir", required=True, help="Dedicated SDK state directory.")
    parser.add_argument("--duration", type=float, default=60, help="Polling duration in seconds (default: 60).")
    parser.add_argument("--poll", type=float, default=2, help="Seconds between scans (default: 2).")
    parser.add_argument("--bind-pq-days", type=int, metavar="DAYS",
                        help=f"Bind the post-quantum key ({ENV_PQ_SEED_FILE}) to the taker wallet for DAYS days "
                             "(1 to 366), print its kid and exit. Scans nothing.")
    args = parser.parse_args(argv)
    if not args.enable and args.bind_pq_days is None:
        parser.error("the following arguments are required: --enable")
    logging.basicConfig(level=logging.INFO)
    client = None
    try:
        client = Client(key_file=args.key_file, network="mainnet", allow_mainnet=True,
                        base_url="https://api.crxfx.com",
                        state_dir=args.state_dir, keepalive=None)
        attach_pq(client, os.environ)
        if args.bind_pq_days is not None:
            a = bind_pq(client, args.bind_pq_days)
            print(f"bound: kid {a.get('kid')} alg {a.get('alg')} address {a.get('address')} "
                  f"chain_id {a.get('chain_id')} expires_at {a.get('expires_at')}")
            return 0
        TestRequestWorker(client, poll=args.poll).run(duration=args.duration)
    except CrxError as e:
        print(f"{e.code}: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        if client is not None:
            client.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
