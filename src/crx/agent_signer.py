"""Sign for an AI agent on this machine, inside limits the account's owner set.

    crx-agent-signer init      prepares the agent's SSH key for CRX sign-in; signs nothing on the account
    crx-agent-signer approve   the owner signs the agent's limits once and connects the account
    crx-agent-signer serve     an MCP server on stdin and stdout the agent calls
    crx-agent-signer stop      the owner ends every agent's limits

The agent never gets the seat key or a login signature. ``serve`` signs a ``Trade`` or a ``WithdrawIntent`` only,
each inside the limits ``approve`` wrote here, and counts each signature on disk first. CRX checks the same limits.
Each signature needs the limits live at CRX too, so a stop on the web ends signing here.
Run ``serve`` as a user whose files the agent cannot read or change: the key file and this folder.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import requests

from . import _eip712 as e7
from ._http import Gateway, rest_message, stamp
from ._keys import load_account
from .errors import ConfigError, CrxError, RefusedToSign
from .signer import as_signer, sign_login, sign_typed

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

DEFAULT_DIR = "~/.crx/agent"
DAY = 86_400
QUOTE_S = 900  # a trade's longest quote end: the contract's 600 s window and five minutes of clock difference
WITHDRAW_S = 7_500  # a withdrawal's longest deadline: the service's two hours and five minutes of clock difference
NAMESPACES = {"crx-agent-auth v1": "crx-agent", "crx-kyb-auth v1": "crx-kyb"}
CASH = ("USD", "USDC")
RATE_BAND = 5  # a trade's rate is at most a fifth away from the rate the owner set for the pair
_AGENT_TYPES = {
    "AgentMandate": [("summary", "string"), ("account", "address"), ("key", "string"), ("kind", "string"),
                     ("targets", "string"), ("perActUsdE6", "uint256"), ("perDayUsdE6", "uint256"),
                     ("expiry", "uint64"), ("nonce", "uint64")],
    "AgentStop": [("account", "address"), ("key", "string"), ("nonce", "uint64")],
}


def dollar_quoted(pair: str) -> bool:
    base, _, quote = pair.partition("/")
    return base not in CASH and quote in CASH


def usd_e6(pair: str, notional_e6: int, rate_e6: int, rates: dict) -> int:
    """Return the trade's size in USD x 10**6. On a pair quoted in dollars the rate sets the size and the agent supplies
    the rate, so the size counts at the higher of that rate and the one the owner set for the pair."""
    base, quote = pair.split("/")
    if base in CASH:
        return notional_e6
    if quote in CASH:
        own = e7.scaled6(rates[pair]) if pair in rates else 0
        if not own:
            raise RefusedToSign(f"refused to sign: the owner set no rate for {pair}; the owner runs crx-agent-signer approve")
        if abs(rate_e6 - own) * RATE_BAND > own:
            raise RefusedToSign(f"refused to sign: the rate is over 20 % away from the owner's rate for {pair}; the owner runs crx-agent-signer approve")
        return -(-notional_e6 * max(rate_e6, own) // 10**6)
    raise RefusedToSign("refused to sign: limits count US dollars and this pair has no dollar side")


def limits_summary(m: dict) -> str:
    """Return the sentence the owner signs, built from the numbers of the mandate, as the service writes it."""
    end = f"Until {time.strftime('%Y-%m-%d %H:%M', time.gmtime(int(m['expiry'])))} UTC."
    each, day = (f"{int(m[k]) // 10**6:,}" + f".{int(m[k]) % 10**6:06d}".rstrip("0").rstrip(".") for k in ("perActUsdE6", "perDayUsdE6"))
    caps = f"Up to USD {each} each, USD {day} in 24 hours."
    if m["kind"] == "trade":
        return f"Agent trades {m['targets'].replace(',', ', ')}. {caps} No withdrawal. {end}"
    return f"Agent withdraws to this account's own wallet. {caps} No trade. {end}"


def agent_typed(primary: str, message: dict, chain_id: int) -> dict:
    """Return the typed data of a mandate or a stop. The types and the domain are this module's own."""
    return {
        "types": {"EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                                   {"name": "chainId", "type": "uint256"}],
                  primary: [{"name": n, "type": t} for n, t in _AGENT_TYPES[primary]]},
        "primaryType": primary, "domain": {"name": "CRX Agent", "version": "1", "chainId": chain_id}, "message": message,
    }


class Desk:
    """The limits, the day's count and the signer of one account, kept in ``folder``."""

    def __init__(self, folder: str | os.PathLike, account: Any, *, http: Any = None,
                 clock: Callable[[], float] = time.time, pq: Any = None) -> None:
        self.dir = Path(folder).expanduser()
        self.signer = as_signer(account)
        self.http = http or requests.Session()
        self.now = clock
        self.pq = pq

    def __getstate__(self) -> Any:
        raise TypeError("a Desk holds a key and cannot be pickled or copied")

    # The owner's side
    def approve(self, limits: dict) -> dict:
        """Connect the account, sign ``limits`` for the agent's key, then keep them here."""
        account = self.signer.address.lower()
        missing = [p for p in limits["pairs"] if dollar_quoted(p) and p not in limits.get("rates", {})]
        if missing:
            raise ConfigError(f"set today's rate for {', '.join(missing)}, such as --rate {missing[0]}=1.17: the size counts at that rate or above")
        self._put_limits({**limits, "account": account})
        self.connect()
        terms = {"kind": limits["kind"], "pairs": limits["pairs"], "days": limits["days"],
                 "perAct": limits["per_act"], "perDay": limits["per_day"]}
        message = self._post("/mandate-text", {"account": account, "key": limits["key"], "terms": terms}).get("message")
        now = self.now()
        want = {"account": account, "key": limits["key"], "kind": limits["kind"],
                "targets": ",".join(sorted(set(limits["pairs"]))) if limits["kind"] == "trade" else account,
                "perActUsdE6": str(e7.scaled6(limits["per_act"])), "perDayUsdE6": str(e7.scaled6(limits["per_day"]))}
        if (not isinstance(message, dict) or {k: message.get(k) for k in want} != want
                or not abs(int(message["expiry"]) - now - limits["days"] * DAY) < 600
                or not abs(int(message["nonce"]) / 1000 - now) < 600
                or message.get("summary") != limits_summary(message)):
            raise RefusedToSign("refused to sign: the service's text is not these limits")
        self._put_limits({**limits, "account": account, "expiry": int(message["expiry"]), "nonce": int(message["nonce"])})
        return self._post("/mandate", {"message": message, "signature": self._sign_agent("AgentMandate", message)})

    def stop(self) -> dict:
        """Sign the end of every agent's limits on the account, and end the limits here."""
        limits = self.limits()
        here = "signing ended here"
        try:
            self._put_limits({**limits, "expiry": 0})
        except OSError:
            here = "this folder is not writable"
        message = {"account": limits["account"], "key": "*", "nonce": int(self.now() * 1000)}
        try:  # CRX's clock, since this machine's can be wrong
            message["nonce"] = int(self._post("/stop-text", {"account": message["account"], "key": "*"})["message"]["nonce"])
        except (CrxError, KeyError, TypeError, ValueError):
            pass
        try:
            out = self._post("/stop", {"message": message, "signature": self._sign_agent("AgentStop", message)})
        except CrxError as e:
            raise CrxError(f"{here}, but CRX did not record the stop: {e} Run stop again.") from None
        return {**out, "here": here}

    def _sign_agent(self, primary: str, message: dict) -> str:
        from eth_account.messages import _hash_eip191_message, encode_typed_data

        td = agent_typed(primary, message, self.limits()["chain_id"])
        return sign_typed(self.signer, td, _hash_eip191_message(encode_typed_data(full_message=td)), message["account"])

    def init(self, limits: dict) -> dict:
        """Keep the agent's SSH key and hosts here, with limits that already ended."""
        self._put_limits({**limits, "account": self.signer.address.lower(), "expiry": 0})
        return {"account": self.signer.address.lower(), "sshPublicKey": self.ssh_key()}

    # The agent's side
    def connect(self) -> dict:
        """Open the account's CRX session at the service. The agent gets the result only."""
        limits = self.limits()
        account, chain = limits["account"], limits["chain_id"]
        ts = stamp(int(self.now() * 1000))
        text = rest_message("POST", "/session", account, account, ts, b"", None if chain == 1 else chain)
        body = {"account": account, "ts": ts, "signature": sign_login(self.signer, text)}
        if self.pq is not None:
            from ._pq import CTX_SIGN_IN, eip191_digest
            body["pq"] = self.pq.header(eip191_digest(text), CTX_SIGN_IN)
        out = self._post("/connect", body)
        return {k: out.get(k) for k in ("account", "connectedUntil")}

    def sign(self, typed_data: Any) -> dict:
        """Return the account's signature of a trade or a withdrawal inside the limits, else raise RefusedToSign."""
        limits = self.limits()
        if self.now() >= limits.get("expiry", 0):
            raise RefusedToSign("refused to sign: the limits ended")
        try:
            primary, message = typed_data["primaryType"], typed_data["message"]
            kind, size = self._read(primary, message, limits)
            own = e7.typed_data(primary, limits["chain_id"], limits["core"], message)
            if e7.typed_mismatch(typed_data, own) is not None:
                raise RefusedToSign("refused to sign: the typed data is not a CRX trade or withdrawal on this account's chain")
            digest = e7.typed_digest(own)
        except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
            raise RefusedToSign("refused to sign: the typed data is not a CRX trade or withdrawal") from None
        if kind != limits["kind"]:
            raise RefusedToSign(f"refused to sign: the limits do not allow a {kind}")
        if self._post("/live", {"account": limits["account"], "key": limits["key"], "nonce": limits.get("nonce")}).get("live") is not True:
            raise RefusedToSign("refused to sign: these limits are not the live ones at CRX; the owner runs crx-agent-signer approve")
        self._count(limits, digest.hex(), size, int(message["ownNonce"]) if kind == "trade" else None)
        return {"signature": sign_typed(self.signer, own, digest, limits["account"])}

    def _read(self, primary: str, m: dict, limits: dict) -> tuple[str, int]:
        """Return the kind and the USD size of a message. Refuse one the owner's limits do not name."""
        if primary == "WithdrawIntent":
            if e7.address(m["account"]) != limits["account"]:
                raise RefusedToSign("refused to sign: the withdrawal is another account's")
            if int(m["deadline"]) > min(self.now() + WITHDRAW_S, limits.get("expiry", 0)):
                raise RefusedToSign("refused to sign: the withdrawal's deadline is past two hours or the end of the limits")
            return "withdraw", int(m["amount"])
        if primary != "Trade":
            raise RefusedToSign("refused to sign: this signer signs trades and withdrawals only")
        pair, side = m["pair"], {"buy": 1, "sell": -1}[m["side"]]
        n, r = int(m["notionalE6"]), int(m["rateE6"])
        if m["summary"] != e7.trade_summary(pair, side, n, r, int(m["premiumBps"]), int(m["maturity"])):
            raise RefusedToSign("refused to sign: the summary does not match the terms")
        if int(m["premiumBps"]) != 0:
            raise RefusedToSign("refused to sign: the trade carries a premium")
        if e7.leg_id_tail(m["ownLegId"]) > min(self.now() + QUOTE_S, limits.get("expiry", 0)):
            raise RefusedToSign("refused to sign: the quote ends past fifteen minutes or the end of the limits")
        if int(m["ownNonce"]) > (self.now() + QUOTE_S) * 1000:  # the API serves the current time; a later one would hold back every trade until then
            raise RefusedToSign("refused to sign: ownNonce is more than fifteen minutes ahead")
        if pair not in limits["pairs"]:
            raise RefusedToSign(f"refused to sign: the limits do not name {pair}")
        return "trade", usd_e6(pair, n, r, limits.get("rates", {}))

    def _count(self, limits: dict, item: str, size: int, nonce: int | None) -> None:
        """Count one signature on disk before it exists. The same typed data, asked again, counts once."""
        now = self.now()
        if now >= limits.get("expiry", 0):
            raise RefusedToSign("refused to sign: the limits ended")
        if not 0 < size <= e7.scaled6(limits["per_act"]):
            raise RefusedToSign("refused to sign: the size is zero or above the limit for one act")
        with self._locked():
            if self.limits() != limits:
                raise RefusedToSign("refused to sign: the limits changed")
            path, day, seen, last = self.dir / "signed.jsonl", 0, False, 0
            text = path.read_text() if path.exists() else ""
            whole = text[:text.rfind("\n") + 1]
            if whole != text:  # a write cut off: its signature never left
                os.truncate(path, len(whole.encode()))
            for line in whole.splitlines():
                row = json.loads(line)
                seen, last = seen or row["id"] == item, max(last, row.get("nonce") or 0)
                if now < row["at"] + DAY + (WITHDRAW_S if limits["kind"] == "withdraw" else QUOTE_S):  # a signature can be used until its own end
                    day += row["size"]
            if seen:
                return
            if nonce is not None and nonce <= last:
                raise RefusedToSign("refused to sign: ownNonce is not above the last one signed here; ask for a new quote")
            if day + size > e7.scaled6(limits["per_day"]):
                raise RefusedToSign("refused to sign: the size is above what is left of the 24-hour limit")
            with open(path, "a") as f:
                f.write(json.dumps({"at": now, "id": item, "size": size, "nonce": nonce}) + "\n")
                f.flush()
                os.fsync(f.fileno())

    @contextmanager
    def _locked(self) -> Iterator[None]:
        if fcntl is None:  # without a file lock two processes could pass the day limit together
            raise ConfigError("this signer needs a file lock; run it on Linux or macOS")
        with open(self.dir / "lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def limits(self) -> dict:
        try:
            return json.loads((self.dir / "limits.json").read_text())
        except (OSError, ValueError):
            raise ConfigError("no limits here; the account's owner runs crx-agent-signer approve") from None

    def ssh_key(self) -> str:
        return " ".join(Path(self.limits()["ssh_key"] + ".pub").read_text().split()[:2])

    def ssh_sign(self, message: str) -> dict:
        """Sign a CRX sign-in challenge with the agent's SSH key. Refuse any other text and any other host."""
        lines = message.split("\n") if isinstance(message, str) else []
        ns = NAMESPACES.get(lines[0]) if lines else None
        host = next((x[6:] for x in lines if x.startswith("host: ")), None)
        if ns is None or host not in self.limits()["hosts"]:
            raise RefusedToSign("refused to sign: not a sign-in challenge of this account's CRX hosts")
        with tempfile.TemporaryDirectory() as tmp:
            text = Path(tmp) / "message"
            text.write_bytes(message.encode())
            done = subprocess.run(["ssh-keygen", "-Y", "sign", "-n", ns, "-f", self.limits()["ssh_key"], str(text)],
                                  capture_output=True, timeout=30, check=False)
            if done.returncode != 0:
                raise RefusedToSign("the SSH key did not sign")
            return {"signature": Path(f"{text}.sig").read_text()}

    def _put_limits(self, limits: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.dir / "limits.json.new"
        with self._locked():
            with open(tmp, "w") as f:
                json.dump(limits, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.dir / "limits.json")

    def _post(self, path: str, body: dict) -> dict:
        base = self.limits()["service"]
        try:
            r = self.http.post(base + path, json=body, timeout=30, allow_redirects=False)
            out = r.json()
        except (requests.RequestException, ValueError):
            raise CrxError("the CRX agent service gave no answer") from None
        if r.status_code != 200 or not isinstance(out, dict):
            raise CrxError(str(out.get("message") if isinstance(out, dict) else "the service refused the call")[:300])
        return out


_TEXT = {"type": "string"}
TOOLS = [
    {"name": "ssh_public_key", "description": "Your SSH public key line, for auth_challenge.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "ssh_sign", "description": "Signs a CRX sign-in challenge with your SSH key. Pass the challenge's message exactly.",
     "inputSchema": {"type": "object", "properties": {"message": _TEXT}, "required": ["message"]}},
    {"name": "connect", "description": "Connects the account to CRX again. Call it on code not_connected.", "inputSchema": {"type": "object", "properties": {}}},
    {"name": "sign", "description": "Signs the typed data of a trade or a withdrawal with the account's key, inside the limits its owner set. Pass sign.typedData of the CRX answer unchanged.",
     "inputSchema": {"type": "object", "properties": {"typedData": {"type": "object"}}, "required": ["typedData"]}},
    {"name": "signer_limits", "description": "The account and the limits its owner set on this machine.", "inputSchema": {"type": "object", "properties": {}}},
]


def answer(desk: Desk, m: Any) -> dict | None:
    """Return the JSON-RPC answer to one MCP message, or None for a notification."""
    if not isinstance(m, dict) or "id" not in m:
        return None
    method, params = m.get("method"), m.get("params") or {}
    if not isinstance(params, dict) or not isinstance(params.get("arguments") or {}, dict) or not isinstance(params.get("name", ""), str):
        return {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32602, "message": "params: an object with a name and an arguments object"}}
    if method == "initialize":
        result: dict = {"protocolVersion": params.get("protocolVersion", "2025-11-25"), "capabilities": {"tools": {}},
                        "serverInfo": {"name": "crx-agent-signer", "version": "1.0.0"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "ping":
        result = {}
    elif method == "tools/call":
        args = params.get("arguments") or {}
        run = {"ssh_public_key": lambda: {"publicKey": desk.ssh_key()}, "ssh_sign": lambda: desk.ssh_sign(args.get("message")),
               "connect": desk.connect, "sign": lambda: desk.sign(args.get("typedData")),
               "signer_limits": lambda: {k: v for k, v in desk.limits().items() if k != "ssh_key"}}.get(params.get("name"))
        bad = run is None
        try:
            out = run() if run else {"message": "no such tool"}
        except (CrxError, OSError, subprocess.SubprocessError) as e:
            bad, out = True, {"message": str(e) if isinstance(e, CrxError) else "the signer failed"}
        result = {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out, "isError": bad}
    else:
        return {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "unknown method"}}
    return {"jsonrpc": "2.0", "id": m["id"], "result": result}


def serve(desk: Desk) -> None:
    for line in sys.stdin:
        try:
            out = answer(desk, json.loads(line))
        except (ValueError, RecursionError):
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "not JSON"}}
        if out is not None:
            print(json.dumps(out), flush=True)


def _limits_of(a: argparse.Namespace) -> dict:
    """Read the chain and the core from the CRX API, never from the agent's side, and return the limits."""
    gw = Gateway(a.api, None, requests.Session())
    chain = next((c for c in gw.request("GET", "/health", auth=False).get("chains", []) if c.get("chain_id") == a.chain_id), None)
    if chain is None:
        raise ConfigError(f"the CRX API does not serve chain {a.chain_id}")
    fp = subprocess.run(["ssh-keygen", "-l", "-f", a.ssh_key + ".pub"], capture_output=True, text=True, timeout=30, check=True).stdout.split()[1]
    if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fp):
        raise ConfigError("the SSH key has no SHA256 fingerprint")
    return {"service": a.service.rstrip("/"), "chain_id": a.chain_id, "core": chain["core"], "key": fp, "ssh_key": a.ssh_key,
            "hosts": a.host, "kind": a.kind, "pairs": [p for p in (a.pairs or "").split(",") if p], "per_act": a.per_act,
            "per_day": a.per_day, "days": a.days, "rates": dict(r.split("=", 1) for r in a.rate)}


def _rate(text: str) -> str:
    pair, _, rate = text.partition("=")
    if not dollar_quoted(pair) or not re.fullmatch(r"\d{1,9}(\.\d{1,6})?", rate) or float(rate) == 0:
        raise argparse.ArgumentTypeError("write it as EUR/USD=1.17")
    return text


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="crx-agent-signer", description=(__doc__ or "").split("\n")[0])
    p.add_argument("--dir", default=DEFAULT_DIR, help="the signer's folder")
    p.add_argument("--key-file", help="the seat key file (default CRX_WALLET_PK_FILE)")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = argparse.ArgumentParser(add_help=False)
    a.add_argument("--service", required=True, help="the CRX agent service URL")
    a.add_argument("--api", required=True, help="the CRX API URL")
    a.add_argument("--chain-id", type=int, required=True)
    a.add_argument("--ssh-key", required=True, help="the agent's SSH private key file")
    a.add_argument("--host", action="append", required=True, help="a CRX host the SSH key signs in to")
    sub.add_parser("init", parents=[a], help="prepare the agent's SSH key").set_defaults(kind="read", pairs="", per_act="0", per_day="0", days=0, rate=[])
    a = sub.add_parser("approve", parents=[a], help="the owner signs the agent's limits")
    a.add_argument("--kind", choices=("trade", "withdraw"), default="trade")
    a.add_argument("--pairs", help="such as USD/MXN,USD/BRL")
    a.add_argument("--rate", action="append", default=[], type=_rate, metavar="EUR/USD=1.17",
                   help="today's rate of a pair quoted in dollars; once for each such pair")
    a.add_argument("--per-act", required=True, help="the most USD in one trade or withdrawal")
    a.add_argument("--per-day", required=True, help="the most USD in any 24 hours")
    a.add_argument("--days", type=int, required=True, help="days until the limits end")
    sub.add_parser("serve", help="the agent's MCP server on stdin and stdout")
    sub.add_parser("stop", help="the owner ends every agent's limits")
    args = p.parse_args(argv)
    try:
        account = load_account(key_file=args.key_file or os.environ.get("CRX_WALLET_PK_FILE"))
        if account is None:
            raise ConfigError("no seat key: set --key-file or CRX_WALLET_PK_FILE")
        desk = Desk(args.dir, account, pq=_pq_signer())
        if args.cmd == "serve":
            serve(desk)
        else:
            print(json.dumps(desk.stop() if args.cmd == "stop" else getattr(desk, args.cmd)(_limits_of(args)), indent=1))
    except (CrxError, OSError, subprocess.SubprocessError) as e:
        print(f"crx-agent-signer: {e}", file=sys.stderr)
        return 2
    return 0


def _pq_signer() -> Any:
    path = os.environ.get("CRX_PQ_KEY_FILE")
    if not path:
        return None
    from . import _pq
    from ._keys import _read_key_file

    return _pq.PqSigner(_pq.load_pq_key(_read_key_file(Path(path).expanduser()).encode()))


if __name__ == "__main__":
    sys.exit(main())
