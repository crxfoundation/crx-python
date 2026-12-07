"""Check the post-quantum sign-in of this machine's seat.

    python -m crx.pq_check [--network testnet|mainnet] [--pq-key-file PATH]
    python -m crx.pq_check --key-path

It reads the settings a Client reads: the environment, then ``.env`` in the working directory. The seat key comes
from ``CRX_WALLET_PK`` or ``CRX_WALLET_PK_FILE``, the post-quantum key from ``--pq-key-file`` or
``CRX_PQ_KEY_FILE``, the gateway from ``CRX_BASE`` or the network. The check:

1. The post-quantum key file is owner-only (0600) and holds an ML-DSA-65 private key.
2. The gateway serves post-quantum sign-in: one unsigned ``POST /v1/pq-keys`` with an empty body. The gateway
   refuses it with a ``pq_`` code and stores nothing.
3. One signed read, ``GET /positions``, carries ``x-crx-pq-sig`` with the key's kid, its signature verifies here
   under the key's public half, and the gateway answers 200. The read needs no deposit.

It prints one line, ``PASS ...`` or ``FAIL ...``, and exits 0 or 1. It changes no file and prints no key material.

``--key-path`` prints the absolute path for a new post-quantum key: ``pq.key`` beside the seat key file that
``CRX_WALLET_PK_FILE`` names (the environment, then ``.env``; relative to the working directory), else
``~/.crx/pq.key``. It sends nothing.
"""

from __future__ import annotations

import argparse
import base64
import os
import stat
import sys
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit

import requests

from . import _env, _pq
from ._keys import ENV_KEY_FILE
from .client import ENV_PQ_KEY_FILE, NETWORKS, Client
from ._http import rest_message
from .errors import CrxError, PqSignatureInvalid, PqSignatureRequired

PROBE_BODY = b"{}"


class Check(Exception):
    """One failed step. Its text is the FAIL line."""


class Recorder:
    """Wrap a session and keep the method, path and headers of each gateway call. It keeps no body."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.sent: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kw: Any) -> Any:
        self.sent.append((method, urlsplit(url).path, dict(kw.get("headers") or {})))
        return self._inner.request(method, url, **kw)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def key_file_mode(path: Path) -> None:
    """Refuse a key file that is missing, not a regular file, or open to other users."""
    try:
        st = path.stat()
    except FileNotFoundError:
        raise Check(f"the post-quantum key file {path} does not exist: make it with crx.generate_pq_key") from None
    except OSError:
        raise Check(f"the post-quantum key file {path} cannot be read") from None
    if not stat.S_ISREG(st.st_mode):
        raise Check(f"the post-quantum key file {path} is not a regular file")
    if os.name == "posix" and st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise Check(f"the post-quantum key file {path} is open to other users (mode {stat.S_IMODE(st.st_mode):04o}); "
                    f"run chmod 600 {path}")


def gateway_serves_pq(c: Client) -> None:
    """Refuse a gateway that does not serve ``POST /v1/pq-keys``."""
    host = c._gw.host
    try:
        r = c._gw._send("POST", _pq.PQ_KEYS_PATH, PROBE_BODY, None, None, {})
    except CrxError as e:
        raise Check(str(e)) from None
    body = c._gw.body_of(r)
    code = str(body.get("code") or "") if isinstance(body, dict) else ""
    if r.status_code == 404:
        raise Check(f"{host} does not serve post-quantum sign-in: POST {_pq.PQ_KEYS_PATH} answered 404")
    if not code.startswith("pq_"):
        raise Check(f"{host} answered POST {_pq.PQ_KEYS_PATH} with HTTP {r.status_code}, not a post-quantum refusal")


def signed_part(c: Client, sent: list[tuple[str, str, dict]]) -> str:
    """Return the kid of the last call's ``x-crx-pq-sig``, once its signature verifies under the key's public
    half."""
    calls = [(m, p, {k.lower(): v for k, v in h.items()}) for m, p, h in sent]
    calls = [call for call in calls if _pq.HEADER in call[2]]
    if not calls:
        raise Check(f"GET /positions carried no {_pq.HEADER}")
    method, path, h = calls[-1]
    words = h[_pq.HEADER].split(" ")
    if len(words) != 3 or words[0] != "v1" or not words[1].startswith("kid=") or not words[2].startswith("sig="):
        raise Check(f"{_pq.HEADER} does not read as v1 kid=<kid> sig=<base64>")
    kid = words[1][4:]
    try:
        sig = base64.b64decode(words[2][4:], validate=True)
    except ValueError:
        sig = b""
    if kid != c.pq_kid or len(sig) != _pq.SIGNATURE_LEN:
        raise Check(f"{_pq.HEADER} names another kid or holds no ML-DSA-65 signature")
    custody = h["x-crx-address"]
    chain = int(h["x-crx-chain"]) if "x-crx-chain" in h else None
    msg = rest_message(method, path, custody, h.get("x-crx-signer", custody), int(h["x-crx-ts"]), b"", chain)
    public = _pq.mldsa().MLDSA65PublicKey.from_public_bytes(c._gw.pq.public_raw)
    try:
        public.verify(sig, _pq.eip191_digest(msg), _pq.CTX_SIGN_IN)
    except Exception:  # noqa: BLE001 - InvalidSignature
        raise Check(f"the {_pq.HEADER} signature does not verify under the key's public half") from None
    return kid


def run(network: str = "testnet", pq_key_file: str | os.PathLike | None = None, session: Any = None) -> str:
    """Run the check and return the PASS line. Raise ``Check`` with the FAIL text."""
    try:
        env = _env.load()
    except CrxError as e:
        raise Check(str(e)) from None
    named = pq_key_file or env.get(ENV_PQ_KEY_FILE)
    if not named:
        raise Check(f"no post-quantum key: set {ENV_PQ_KEY_FILE} or pass --pq-key-file")
    path = Path(named).expanduser()
    key_file_mode(path)
    rec = Recorder(session if session is not None else requests.Session())
    try:
        c = Client(network=network, allow_mainnet=network == "mainnet", pq_key_file=path, session=rec,
                   keepalive=None)
    except CrxError as e:
        raise Check(str(e)) from None
    if c.address is None:
        raise Check("no seat key: set CRX_WALLET_PK_FILE or CRX_WALLET_PK")
    gateway_serves_pq(c)
    first = len(rec.sent)
    try:
        c.positions()
    except PqSignatureRequired:
        raise Check("the gateway requires the post-quantum part and read none") from None
    except PqSignatureInvalid:
        raise Check(f"the gateway refused key {c.pq_kid}: bind it with bind_pq_key, or bind it again when its "
                    "binding expired") from None
    except CrxError as e:
        raise Check(f"GET /positions failed: {e.code}: {e}") from None
    kid = signed_part(c, rec.sent[first:])
    return (f"PASS post-quantum sign-in: GET /positions answered 200 with {_pq.HEADER} kid {kid}, signature verified "
            f"({c.network}, {c._gw.host})")


def key_path() -> Path:
    """Return the absolute path for a new ``pq.key``: beside the ``CRX_WALLET_PK_FILE`` seat key, else in ``~/.crx``."""
    seat = _env.load().get(ENV_KEY_FILE)
    folder = Path(seat).expanduser().absolute().parent if seat else Path("~/.crx").expanduser()
    return folder / "pq.key"


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m crx.pq_check", description="Check the post-quantum sign-in.")
    p.add_argument("--network", default="testnet", choices=sorted(NETWORKS), help="default: testnet")
    p.add_argument("--pq-key-file", help=f"default: {ENV_PQ_KEY_FILE}")
    p.add_argument("--key-path", action="store_true", help="print the path for a new pq.key, beside the seat key")
    a = p.parse_args(argv)
    if a.key_path:
        try:
            print(key_path())
        except CrxError as e:
            print(f"FAIL {e}")
            return 1
        return 0
    try:
        line = run(a.network, a.pq_key_file)
    except Check as e:
        print(f"FAIL {e}")
        return 1
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
