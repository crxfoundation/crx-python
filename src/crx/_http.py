"""Gateway transport: signed REST calls, or a session token in custodian mode."""

from __future__ import annotations

import json
import logging
import random
import re
import ssl
import threading
import time
import weakref
from typing import Any
from urllib.parse import urlencode, urlsplit

import requests
from eth_utils import keccak
from requests.structures import CaseInsensitiveDict

from .errors import (
    BadAnswer, ConfigError, CrxError, MarkUnavailable, NetworkError, ServerError, clean, from_gateway, wait_secs,
)
from ._pq import CTX_SIGN_IN, HEADER as PQ_HEADER, eip191_digest
from .signer import as_signer, sign_login

log = logging.getLogger("crx")
SESSION_HEADER = "x-crx-session"
SESSION_MARGIN = 60.0  # seconds before expiry to mint a new token
GET_RETRY_PAUSE = 0.5  # seconds before the single GET retry; /markets waits 1 to 2 times this
# Errors that retry a GET once. MarkUnavailable means the gateway has no market price yet.
GET_RETRIED = (NetworkError, ServerError, MarkUnavailable)
RESTARTING = "service_restarting"  # the 503 code of a gateway that restarts or hands over
RESTART_WAIT = 1.0  # seconds before the next send when the 503 names no Retry-After
RESTART_WAIT_MIN = 0.5  # the shortest wait, in seconds, before the next send
RESTART_CAP = 6.0  # seconds from the first send after which no send goes
_TOKEN = re.compile(r"[0-9a-f]{64}")


def host_of(url: str) -> str:
    """Return the host only, so a secret in the path, query or userinfo never prints."""
    return clean(urlsplit(url).hostname or "?", 100)


_TLS_SEEN: weakref.WeakSet = weakref.WeakSet()  # TLS sockets that a DEBUG line already names
_TLS_LOCK = threading.Lock()


def tls_line(sock: ssl.SSLSocket) -> str:
    """Return the TLS version and the key exchange group of ``sock``. Before Python 3.15 the ``ssl`` module cannot
    read the group: the line then names the linked TLS library and whether it offers hybrid post-quantum key exchange
    (OpenSSL 3.5 or later)."""
    group = getattr(sock, "group", None)  # ssl.SSLSocket.group(), Python 3.15 or later
    name = group() if group is not None else None
    if name:
        return f"{sock.version()}, key exchange {name}"
    lib = ssl.OPENSSL_VERSION
    hybrid = "unknown" if not lib.startswith("OpenSSL ") else "yes" if ssl.OPENSSL_VERSION_INFO >= (3, 5) else "no"
    return f"{sock.version()}, key exchange group not shown by this Python; {lib}, hybrid post-quantum: {hybrid}"


def _log_tls(r: requests.Response, *args: Any, **kwargs: Any) -> requests.Response:
    """Response hook: log one DEBUG line for each new TLS connection. A failure here never fails the call."""
    try:
        sock = getattr(getattr(r.raw, "connection", None), "sock", None)
        if isinstance(sock, ssl.SSLSocket):
            with _TLS_LOCK:
                if sock in _TLS_SEEN:
                    return r
                _TLS_SEEN.add(sock)
            log.debug("%s: %s", host_of(r.url), tls_line(sock))
    except Exception:
        pass
    return r


def debug_hooks(session: Any) -> dict[str, Any]:
    """Return the ``hooks=`` argument that logs each new TLS connection when the ``crx`` logger is at DEBUG and
    ``session`` is a ``requests.Session``, else {}. The session's own response hooks run first: a request hook list
    replaces the session's."""
    if not log.isEnabledFor(logging.DEBUG) or not isinstance(session, requests.Session):
        return {}
    own = session.hooks.get("response") or []
    return {"hooks": {"response": [*([own] if callable(own) else own), _log_tls]}}


# signer_line: the login message names the signer. no_signer_line: the gateway recovers it.
AUTH_SHAPE = "signer_line"
_STAMP_LOCK = threading.Lock()
_last_stamp = 0


def stamp(now_ms: int) -> int:
    """Return a Unix time in milliseconds above the last one in this process, so each signed call is unique."""
    global _last_stamp
    with _STAMP_LOCK:
        _last_stamp = max(int(now_ms), _last_stamp + 1)
        return _last_stamp


def rest_message(
    method: str, path: str, custody: str, signer: str, ts: int, raw: bytes, chain_id: int | None = None,
) -> str:
    """Build the CRX-REST-LOGIN message. ``Body`` is the keccak256 of the exact body bytes.
    With ``chain_id``, ``Chain: <id>`` follows ``Audience``."""
    lines = ["CRX-REST-LOGIN", "Audience: crx-gateway"]
    if chain_id is not None:
        lines.append(f"Chain: {int(chain_id)}")
    lines += [f"Method: {method}", f"Path: {path}", f"Custody: {custody.lower()}"]
    if AUTH_SHAPE == "signer_line":
        lines.append(f"Signer: {signer.lower()}")
    lines += [f"Timestamp: {ts}", f"Body: 0x{keccak(raw).hex()}"]
    return "\n".join(lines)


def restart_pause(e: CrxError | None) -> float | None:
    """Return the seconds to wait before the next send after the 503 ``service_restarting`` refusal ``e``, else
    None: its Retry-After, ``RESTART_WAIT`` when it names none, ``RESTART_WAIT_MIN`` at least."""
    if e is None or e.status != 503 or e.gateway_code != RESTARTING:
        return None
    secs = wait_secs(e.details)
    return max(RESTART_WAIT if secs is None else secs, RESTART_WAIT_MIN)


def merged(answers: list[requests.Response]) -> requests.Response:
    """Return the last of ``answers``, 503 ``service_restarting`` answers with JSON bodies, with the ``details``
    of all of them: a later value wins, and a member only an earlier answer names stays."""
    last = answers[-1]
    if len(answers) == 1:
        return last
    bodies = [Gateway.body_of(a) for a in answers]
    details: dict = {}
    for b in bodies:
        if isinstance(b, dict) and isinstance(b.get("details"), dict):
            details.update(b["details"])
    out = requests.Response()
    out.status_code, out.url, out.encoding = last.status_code, getattr(last, "url", "") or "", "utf-8"
    out.headers = CaseInsensitiveDict(getattr(last, "headers", None) or {})
    out._content = json.dumps({**bodies[-1], "details": details}).encode()
    return out


def takes_session(method: str, path: str) -> bool:
    """Return True for calls a session token covers: all but the mint and the viewer grants."""
    return path != "/session" and not (method in ("PUT", "DELETE") and path.startswith("/viewers/"))


def user_agent() -> str:
    """The User-Agent of a gateway call: ``crx-python/<version> python-requests/<version>``."""
    from . import __version__
    return f"crx-python/{__version__} {requests.utils.default_user_agent()}"


class Gateway:
    """Gateway HTTP client. With ``login``, one signed ``POST /session`` mints a token for later calls.
    A gateway with session tokens off gets signed headers on every call."""

    def __init__(
        self, base_url: str, account: Any, session: requests.Session, timeout: float = 10, login: bool = False,
    ) -> None:
        u = urlsplit(base_url)
        local = u.hostname in ("localhost", "127.0.0.1", "::1")
        if u.scheme != "https" and not (u.scheme == "http" and local):
            raise ConfigError("the gateway URL must be https (http only for localhost)")
        if u.username or u.password:
            raise ConfigError("the gateway URL must not carry credentials")
        self.base_url = base_url.rstrip("/")
        self._signer = as_signer(account)
        self.pq: Any = None  # a _pq.PqSigner: adds x-crx-pq-sig to each signed call
        self.custody: str | None = None  # account read as a viewer, None for the signer's own seat
        self.chain_id: int | None = None  # the signed Chain line and x-crx-chain; None on chain 1
        self.collateral_tape = False
        self._session = session
        self._timeout = timeout
        self.login = login
        self._clock = time.time
        self._mono = time.monotonic  # the clock of the resend cap
        self._lock = threading.Lock()
        self._token: str | None = None
        self._token_until = 0.0
        self._sessions_off = False
        self.sleep = time.sleep
        self.tape_read = 0.0  # time.monotonic() of the last 200 to GET /trades

    def __repr__(self) -> str:
        return f"Gateway({host_of(getattr(self, 'base_url', ''))})"

    def __getstate__(self) -> Any:
        raise TypeError("a Gateway holds a key and cannot be pickled or copied")

    @property
    def host(self) -> str:
        return host_of(self.base_url)

    def headers(self, method: str, path: str, raw: bytes = b"") -> dict[str, str]:
        """Return the signed auth headers, with ``x-crx-signer`` when the signer is not the custody,
        ``x-crx-chain`` when ``chain_id`` is set, and ``x-crx-pq-sig`` when ``pq`` is set: the ML-DSA-65
        signature of the login's EIP-191 digest."""
        if self._signer is None:
            raise ConfigError("this call needs the seat key: set CRX_WALLET_PK or pass key=")
        signer = self._signer.address.lower()
        custody = self.custody or signer
        ts = stamp(int(self._clock() * 1000))
        msg = rest_message(method, path, custody, signer, ts, raw, self.chain_id)
        out = {"x-crx-address": custody, "x-crx-ts": str(ts)}
        if self.chain_id is not None:
            out["x-crx-chain"] = str(int(self.chain_id))
        if signer != custody:
            out["x-crx-signer"] = signer
        out["x-crx-sig"] = sign_login(self._signer, msg)
        if self.pq is not None:
            out[PQ_HEADER] = self.pq.header(eip191_digest(msg), CTX_SIGN_IN)
        return out

    def _uses_session(self, method: str, path: str) -> bool:
        return self.login and self.custody is None and not self._sessions_off and takes_session(method, path)

    def token(self) -> str | None:
        """Return the live session token, minting one when needed, or None when sessions are off."""
        with self._lock:
            if self._token is not None and self._clock() < self._token_until:
                return self._token
            self._token = None
            if self._sessions_off:
                return None
            try:
                r = self._send("POST", "/session", b"", None, None, self.headers("POST", "/session"))
                if r.status_code == 404:
                    self._sessions_off = True
                    log.warning("%s has session tokens off: every call signs its own login", self.host)
                    return None
                body = self.parse(r)
            except GET_RETRIED as e:
                e.login = True  # request() does not retry a failed POST /session
                raise
            me = self._signer.address.lower()
            tok, ttl = body.get("token"), body.get("ttl_ms")
            if (not isinstance(tok, str) or not _TOKEN.fullmatch(tok) or str(body.get("custody")).lower() != me
                    or str(body.get("signer")).lower() != me or isinstance(ttl, bool) or not isinstance(ttl, int)
                    or ttl <= 0):
                raise BadAnswer("POST /session sent a token this SDK cannot use")
            life = ttl / 1000
            self._token, self._token_until = tok, self._clock() + max(life - SESSION_MARGIN, life / 2)
            return tok

    def drop_token(self, token: str) -> None:
        """Forget ``token``: the next call mints another."""
        with self._lock:
            if self._token == token:
                self._token = None

    def _send(
        self, method: str, path: str, raw: bytes, query: dict | None, timeout: float | None, auth: dict,
    ) -> requests.Response:
        headers = {"accept": "application/json", **auth}
        if path == "/trades" and self.collateral_tape:
            headers["X-CRX-Collateral"] = "v1"
        if raw:
            headers["content-type"] = "application/json"
        # The gateway reads the SDK and its version here; a User-Agent the caller set on its session stays.
        if (getattr(self._session, "headers", None) or {}).get("User-Agent") in (None, requests.utils.default_user_agent()):
            headers["user-agent"] = user_agent()
        url = self.base_url + path + ("?" + urlencode(query) if query else "")
        failed = None
        try:
            # No redirects: signed headers and tokens go to this host only.
            r = self._session.request(
                method, url, headers=headers, data=raw or None, timeout=timeout or self._timeout,
                allow_redirects=False, **debug_hooks(self._session))
        except requests.RequestException as e:
            failed = type(e).__name__
        else:
            if ("X-CRX-Collateral" in headers and 200 <= r.status_code < 300
                    and r.headers.get("X-CRX-Collateral") != "v1"):
                raise BadAnswer("Missing collateral acknowledgement")
            if method == "GET" and path == "/trades" and r.status_code == 200:
                self.tape_read = time.monotonic()
            return r
        # Raised outside the except block: no context carries the URL.
        raise NetworkError(f"{self.host} did not answer ({failed})")

    def raw_request(
        self, method: str, path: str, *, body: Any = None, query: dict | None = None, auth: bool = True,
        timeout: float | None = None, resend: bool = True, within: float | None = None, collateral: bool = False,
    ) -> requests.Response:
        """Send one call. A 401 on a session token mints a new token and resends once.

        The resend is safe: the gateway refuses a bad token before it reads the call.

        An authenticated POST that answers 503 ``service_restarting`` goes again after each Retry-After
        (``restart_pause``), with the same body bytes, while it answers so. A ``POST /session`` sign-in that meets
        the restart does the same, for any call, GETs included. Each send signs new auth headers: the gateway
        refuses a stamp from before its restart. A session call sends its token again. No send starts later than
        ``RESTART_CAP`` s after the first, on the monotonic clock, nor later than ``within`` s when that is
        shorter. Once a POST was sent again, only a 2xx answer goes back as received. Any other answer, or no
        answer, goes back as its 503 ``service_restarting``, with the details of each such 503 (a later value
        wins), because the gateway can hold the first send. ``resend=False`` sends the POST and its sign-in once
        each, for a caller that repeats on its own.
        """
        raw = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
        resends = auth and resend
        cap = RESTART_CAP if within is None else max(0.0, min(RESTART_CAP, within))
        t0, waited = self._mono(), 0.0
        restarts: list[requests.Response] = []  # each 503 service_restarting this POST answered

        def late() -> bool:
            return max(self._mono() - t0, waited) > cap

        while True:
            try:
                r = self._call(method, path, raw, query, auth, timeout, late if restarts else None, collateral)
            except CrxError as e:
                if not (resends and getattr(e, "login", False) and restart_pause(e) is not None):
                    if not restarts:
                        raise
                    log.info("POST %s: %s after a resend; the call reads as its 503", clean(path, 100), e.code)
                    return merged(restarts)
                r, refusal, what = None, e, "POST /session"
            else:
                what = f"{method} {clean(path, 100)}"
                post = resends and method == "POST" and r.status_code == 503
                refusal = self.error_of(r, self.host) if post else None
                if restarts and restart_pause(refusal) is None and not 200 <= r.status_code < 300:
                    log.info("%s: HTTP %s after a resend; the call reads as its 503", what, r.status_code)
                    return merged(restarts)
            pause = restart_pause(refusal)
            if pause is None:
                return r
            if r is not None:
                restarts.append(r)
            if max(self._mono() - t0, waited) + pause > cap:
                if restarts:
                    return merged(restarts)
                raise refusal
            log.info("%s: 503 %s; sending it again in %s s", what, RESTARTING, pause)
            self.sleep(pause)
            waited += pause

    def _call(
        self, method: str, path: str, raw: bytes, query: dict | None, auth: bool, timeout: float | None,
        late: Any = None, collateral: bool = False,
    ) -> requests.Response:
        """Send ``raw`` on the session token when one covers the call, else with new signed headers. After a
        refused token, no new token and no second send go once ``late()`` is true: the 401 goes back."""
        profile = {"X-CRX-Collateral": "v1"} if collateral else {}
        if auth and self._uses_session(method, path):
            for i in range(2):
                if i and late is not None and late():
                    return r
                tok = self.token()
                if tok is None:
                    break
                r = self._send(method, path, raw, query, timeout, {SESSION_HEADER: tok, **profile})
                if r.status_code != 401:
                    return r
                self.drop_token(tok)
            else:
                return r
        # The signed path carries no query string.
        return self._send(method, path, raw, query, timeout, {**self.headers(method, path, raw), **profile} if auth else {})

    def request(
        self, method: str, path: str, *, body: Any = None, query: dict | None = None, auth: bool = True,
        ok: tuple[int, ...] = (200,), timeout: float | None = None, resend: bool = True,
        within: float | None = None, collateral: bool = False,
    ) -> dict:
        """Send one call and parse the answer. Retry a GET once on a ``GET_RETRIED`` error. ``resend`` and
        ``within`` go to ``raw_request``."""
        try:
            return self.parse(self.raw_request(method, path, body=body, query=query, auth=auth, timeout=timeout,
                                               resend=resend, within=within, collateral=collateral), ok)
        except GET_RETRIED as e:
            if method != "GET" or getattr(e, "login", False):
                raise
            pause = random.uniform(GET_RETRY_PAUSE, 2 * GET_RETRY_PAUSE) if path == "/markets" else GET_RETRY_PAUSE
            log.info("GET %s: %s; sending it once more in %s s", clean(path, 100), e.code, pause)
        self.sleep(pause)
        return self.parse(self.raw_request(method, path, body=body, query=query, auth=auth, timeout=timeout, collateral=collateral), ok)

    @staticmethod
    def body_of(r: requests.Response) -> Any:
        try:
            return r.json()
        except ValueError:
            return None

    @staticmethod
    def error_of(r: requests.Response, host: str = "") -> CrxError:
        """Return the typed error of a refused answer."""
        body = Gateway.body_of(r)
        text = "" if isinstance(body, dict) else (r.text or "")[:8192]
        headers = getattr(r, "headers", None) or {}
        return from_gateway(
            r.status_code, body, text, host=host or host_of(getattr(r, "url", "") or ""),
            retry_after=headers.get("Retry-After"))

    def parse(self, r: requests.Response, ok: tuple[int, ...] = (200,)) -> dict:
        """Return the JSON object of an ``ok`` answer, or ``{}`` for a 204. Raise on any other status."""
        body = self.body_of(r)
        if r.status_code not in ok:
            raise self.error_of(r, self.host)
        if r.status_code == 204:
            return {}
        if not isinstance(body, dict):
            raise BadAnswer(f"{self.host} sent an answer that is not a JSON object", status=r.status_code)
        return body
