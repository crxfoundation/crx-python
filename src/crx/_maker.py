"""Maker calls: read open RFQs, sign and post binding quotes, wait for the accept."""

from __future__ import annotations

import logging
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Iterator

from eth_utils import keccak

from . import _collateral
from . import _eip712 as e7
from ._bind import QUOTE_WINDOW, utc
from ._http import Gateway
from .errors import (
    AlreadyAccepted, BadAnswer, BadRequest, CrxError, LegIdTaken, LegLive, NetworkError, NoQuotes, QuoteLost,
    RateLimited, RefusedToSign, ServerError, UnknownOrEnded, clean,
)
from .models import Drop, MakerQuote, Rfq, Trade, _final, _provisional, _side_of, dec, ms_to_dt, pair_label

if TYPE_CHECKING:
    from .client import Client

log = logging.getLogger("crx")

PAGE = 1000  # the gateway's cap on /trades rows per page
TAPE_BURST = 40  # pages one tape read sends back to back; the gateway's default read burst is 60
TAPE_GAP = 0.25  # seconds before each later page: 4 a second, under the default read rate of 5 a second
TAPE_WAITS = 5  # rate-limit waits one tape read takes before it raises
TAPE_WAIT_MAX = 30.0  # longest Retry-After, in seconds, a tape read waits
U64_MAX = 2**64 - 1
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MS = timedelta(milliseconds=1)
LIVE = ("open", "quoted")  # RFQ statuses that take a quote
AFTER_ACCEPT = ("accepted", "opened", "settled", "armed", "signing", "consenting")
TRANSIENT = (NetworkError, ServerError, RateLimited)
QUOTE_MIN_LIFE = 60  # seconds: the gateway refuses a quote that ends sooner
KEEPALIVE_S = 5.0  # default seconds between two /trades reads of a maker seat
KEEPALIVE_RANGE = (1.0, 10.0)  # the gateway counts a maker live for 15 s after a /trades read
LIVE_READ_S = 2.0  # seconds each quote_live() round reads new RFQs
LIVE_DROP_AFTER = timedelta(seconds=10)  # quote_live() drops an unaccepted quote this long after closes_at
LOST = {
    "another_maker": "the taker accepted another quote",
    "expired": "the RFQ ended with no accept",
    "cancelled": "the RFQ was cancelled",
    "dropped": "the quote was dropped: by your drop, by your later quote, or by a gateway restart",
}


def _int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _word(value: Any) -> str | None:
    s = value.lower() if isinstance(value, str) else ""
    return s if len(s) == 66 and s[:2] == "0x" and all(ch in "0123456789abcdef" for ch in s[2:]) else None


def _slash(pair: Any) -> str:
    s = "".join(ch for ch in str(pair or "").upper() if ch.isalpha())
    return f"{s[:3]}/{s[3:]}" if len(s) == 6 else str(pair or "")


def _plain(d: Decimal) -> str:
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def rfq_of(d: dict, seq: Any = None, quotes: Any = (), *, profile: bool = False) -> Rfq | None:
    """Build an ``Rfq`` from an ``rfq.opened`` event or an RFQ view, or None without an RFQ id."""
    rid = _word(d.get("rfq_id"))
    if rid is None:
        return None
    qe_max = _int(d.get("quote_expiry_max"))
    rows = tuple(q for q in quotes if isinstance(q, dict)) if isinstance(quotes, (list, tuple)) else ()
    cid = d.get("client_rfq_id")
    terms = _collateral.context(d, profile)
    if terms and d.get("kind", "open") != "open":
        raise BadAnswer("Collateral requires an opening RFQ")
    for row in rows:
        _collateral.echo(row, terms)
    return Rfq(
        collateral=terms.get("collateral"),
        rfq_id=rid, pair=_slash(d.get("pair")), side=_side_of(d.get("side")), notional=dec(d.get("notional")),
        expiry=ms_to_dt(_int(d.get("expiry"))),
        quote_expiry_max=ms_to_dt(qe_max * 1000) if qe_max is not None else None,
        premium_bps=_int(d.get("premium_bps")), kind=str(d.get("kind") or "open"),
        status=d.get("status") if isinstance(d.get("status"), str) else None,
        closes_at=ms_to_dt(_int(d.get("closes_at"))),
        client_rfq_id=cid if isinstance(cid, str) and cid else None,
        seq=seq if isinstance(seq, int) and not isinstance(seq, bool) else None, quotes=rows, raw=dict(d),
    )


def _quotable(r: Rfq, chain: str, now_ms: float) -> bool:
    """Return True for another seat's open RFQ on this chain that still takes quotes."""
    d = r.raw
    if r.kind != "open" or d.get("chain") != chain or r.own:
        return False
    if r.status is not None and r.status not in LIVE:
        return False
    closes = r.closes_at.timestamp() * 1000 if r.closes_at else None
    qe = _int(d.get("quote_expiry_max"))
    return (closes is None or closes > now_ms) and (qe is None or qe * 1000 > now_ms)


class Keepalive:
    """Keep a maker seat live: read one ``/trades`` row when the client read none for ``every`` seconds."""

    def __init__(self, gw: Gateway, every: float) -> None:
        self._gw, self._every = gw, every
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="crx-keepalive", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        tried = 0.0
        while True:
            left = max(self._gw.tape_read, tried) + self._every - time.monotonic()
            if left > 0:
                if self._stop.wait(left):
                    return
                continue
            if self._stop.is_set():
                return
            tried = time.monotonic()
            try:
                r = self._gw.raw_request("GET", "/trades", query={"after": 0, "limit": 1})
                if r.status_code != 200:
                    log.info("keepalive: GET /trades answered %s", r.status_code)
            except Exception as e:  # noqa: BLE001 - the thread ends on stop() only
                log.info("keepalive: GET /trades failed (%s)", getattr(e, "code", type(e).__name__))


class Pace:
    """The pace of one read of the ``/trades`` tape. The first ``TAPE_BURST`` pages go back to back and each
    later page waits ``TAPE_GAP`` s, so a long tape stays under the read limit. A 429 waits its Retry-After
    (at least 1 s) and reads the same page again, at most ``TAPE_WAITS`` times a read; a wait longer than
    ``TAPE_WAIT_MAX`` s, one that ends after ``until`` on the client clock, or one after ``stop`` is set, raises."""

    def __init__(self, c: "Client", until: float | None = None, stop: Any = None):
        self.c, self.until, self.stop, self.pages, self.waits = c, until, stop, 0, 0

    def get(self, after: int) -> dict:
        if self.pages >= TAPE_BURST:
            self.c._sleep(TAPE_GAP)
        self.pages += 1
        while True:
            try:
                return self.c._gw.request("GET", "/trades", query={"after": after, "limit": PAGE})
            except RateLimited as e:
                pause = max(e.retry_after or 1.0, 1.0)
                if (self.waits >= TAPE_WAITS or pause > TAPE_WAIT_MAX or
                        (self.until is not None and self.c._clock() + pause > self.until) or
                        (self.stop is not None and self.stop.is_set())):
                    raise
                self.waits += 1
                log.info("GET /trades: rate limited; reading the page after %s again in %g s", after, pause)
                self.c._sleep(pause)


def _page(c: "Client", cursor: int, pace: Pace | None = None) -> tuple[list, int]:
    page = (pace or Pace(c)).get(cursor)
    rows, seq = page.get("trades"), page.get("seq")
    if not isinstance(rows, list) or not isinstance(seq, int) or isinstance(seq, bool):
        raise BadAnswer("/trades sent a page this SDK cannot read")
    if len(rows) >= PAGE and seq <= cursor:
        raise BadAnswer("/trades did not advance its seq")
    return rows, max(cursor, seq)


def _page_with_restore(
    c: "Client", cursor: int, recover_restore: bool, pace: Pace | None = None,
) -> tuple[list, int, bool]:
    try:
        rows, cursor = _page(c, cursor, pace)
        return rows, cursor, False
    except CrxError as e:
        if not (recover_restore and cursor > 0 and e.status == 409 and e.code == "conflict" and
                e.details.get("field") == "after"):
            raise
        log.info("rfqs: restored tape rejected cursor %s; reading again from 0", cursor)
        rows, cursor = _page(c, 0, pace)
        return rows, cursor, True


class RoundTape:
    """What ``GET /trades`` says of one round. A view that reads ended does not prove how the round ended.

    ``says(kind, data)`` names one event of the tape: ``won``, ``lost``, ``cancelled`` or None. The strongest
    word stands: ``won``, then ``lost``, then ``cancelled``."""

    RANK = (None, "cancelled", "lost", "won")

    def __init__(self, c: "Client", after: int, says: Any):
        self.c, self.seq, self.says = c, after, says
        self.said: str | None = None

    def read(self, until: float | None) -> str | None:
        """Read to the last page. Return the word, or None when no event names one. A read that stops before the
        last page returns ``won`` or None. A restored tape is read once from the start."""
        pace, restored = Pace(self.c, until), False
        while True:
            try:
                rows, seq = _page(self.c, self.seq, pace)
            except CrxError as e:
                if self.seq and not restored and e.status == 409 and e.details.get("field") == "after":
                    restored, self.seq, self.said = True, 0, None
                    continue
                log.info("GET /trades: %s; the round is not decided", e.code)
                return "won" if self.said == "won" else None
            for row in rows:
                d = row.get("data") if isinstance(row, dict) else None
                if isinstance(d, dict):
                    self.said = max(self.said, self.says(row.get("type"), d), key=self.RANK.index)
            self.seq = seq
            if len(rows) < PAGE:
                return self.said


def _opened(rows: list, profile: bool) -> Iterator[Rfq]:
    for row in rows:
        if isinstance(row, dict) and row.get("type") == "rfq.opened" and isinstance(row.get("data"), dict):
            r = rfq_of(row["data"], row.get("seq"), profile=profile)
            if r is not None:
                yield r


def stream(
    c: "Client", after: int | None, wait: float | None, poll: float, stop: Any = None, only: Any = None,
    recover_restore: bool = False,
) -> Iterator[Rfq]:
    """Yield open RFQs from the ``/trades`` tape, oldest first, once each, until ``wait`` ends or ``stop`` is set.

    With ``recover_restore``, one cursor conflict per stream reads the tape again from 0; a second raises.
    """
    rid = None
    if only is not None:
        rid = _word(getattr(only, "rfq_id", only))
        if rid is None:
            raise BadRequest("only is an Ask, or an RFQ id")
    cursor = int(after or 0)
    end = None if wait is None else c._clock() + max(float(wait), 0.0)
    backlog: list[Rfq] = []
    pace = Pace(c, end)
    while True:
        rows, cursor, rewound = _page_with_restore(c, cursor, recover_restore, pace)
        if rewound:
            recover_restore = False
            backlog.clear()
        backlog = [r for r in backlog if _quotable(r, c.chain_key, c._clock() * 1000)]
        backlog += [r for r in _opened(rows, c._gw.collateral_tape) if _quotable(r, c.chain_key, c._clock() * 1000)]
        if len(rows) < PAGE:
            break
    rfqs = _follow(c, cursor, backlog, end, poll, stop, recover_restore)
    return rfqs if rid is None else _only(rfqs, rid, stop)


def _only(rfqs: Iterator[Rfq], rfq_id: str, stop: Any) -> Iterator[Rfq]:
    """Yield the RFQ ``rfq_id`` from ``rfqs``. Raise ``NoQuotes`` when the wait ends before it."""
    for r in rfqs:
        if r.rfq_id == rfq_id:
            yield r
            return
    if stop is None or not stop.is_set():
        raise NoQuotes("the RFQ did not show in this account's open RFQs before the wait ended",
                       details={"rfq_id": rfq_id})


def _follow(
    c: "Client", cursor: int, backlog: list[Rfq], end: float | None, poll: float, stop: Any,
    recover_restore: bool = False,
) -> Iterator[Rfq]:
    seen: set[str] = set()
    pending = list(backlog)
    while True:
        for r in pending:
            if r.rfq_id in seen or not _quotable(r, c.chain_key, c._clock() * 1000):
                continue
            seen.add(r.rfq_id)
            if len(seen) > 10_000:
                seen.clear()
            yield r
        pending = []
        if (end is not None and c._clock() >= end) or (stop is not None and stop.is_set()):
            return
        c._sleep(poll)
        pace = Pace(c, end, stop)
        try:
            while True:
                rows, cursor, rewound = _page_with_restore(c, cursor, recover_restore, pace)
                if rewound:
                    recover_restore = False
                    pending.clear()
                pending += list(_opened(rows, c._gw.collateral_tape))
                if len(rows) < PAGE:
                    break
        except TRANSIENT as e:
            log.warning("rfqs: %s; reading again in %s s", e.code, poll)


def read(c: "Client", rfq_id: Any) -> Rfq:
    rid = _word(rfq_id)
    if rid is None:
        raise BadRequest("rfq_id is a 0x 32-byte hex word")
    view = c._gw.request("GET", f"/rfqs/{rid}", collateral=c._gw.collateral_tape)
    r = rfq_of(view, None, view.get("quotes") or (), profile=c._gw.collateral_tape)
    if r is None or r.rfq_id != rid:
        raise BadAnswer(f"/rfqs/{rid} answered for another RFQ")
    return r


def _rate(value: Any) -> Decimal:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise BadRequest("rate is not a number") from None
    if not d.is_finite() or d <= 0:
        raise BadRequest("rate must be above zero")
    if d.scaleb(6) != d.scaleb(6).to_integral_value():
        raise BadRequest("rate has more than 6 decimals")
    if int(d.scaleb(6)) > U64_MAX:
        raise BadRequest("rate is out of range")
    return d


def own_terms(premium_bps: Any, expiry: Any) -> None:
    """Raise ``BadRequest`` when the maker's premium or expiry, as ``send_quote`` takes them, is not valid."""
    if isinstance(premium_bps, bool) or not isinstance(premium_bps, int) or not -32_768 <= premium_bps <= 32_767:
        raise BadRequest("premium_bps is an integer from -32768 to 32767")
    if isinstance(expiry, datetime):
        if expiry.utcoffset() is None:
            raise BadRequest("expiry needs a timezone, e.g. datetime(..., tzinfo=timezone.utc)")
        return
    if expiry is None or (isinstance(expiry, timedelta) and expiry > timedelta(0)):
        return
    if isinstance(expiry, int) and not isinstance(expiry, bool) and expiry > 0:
        return
    raise BadRequest("expiry is a datetime, a timedelta above zero, or unix ms")


def _ms(t: datetime) -> int:
    """Return an aware datetime as whole unix milliseconds."""
    return (t - EPOCH) // MS


def _day(ms: int) -> str:
    try:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, OverflowError, OSError):
        return f"unix ms {ms}"


def _check_expiry(r: Rfq, served: int, own: Any, now_ms: float) -> None:
    """Raise ``RefusedToSign`` when the served expiry differs from the maker's expiry."""
    if own is None:
        if r.expiry is None:
            log.warning("rfq %s: the Rfq shows no expiry; the served expiry is %s", r.rfq_id, _day(served))
        elif not isinstance(r.expiry, datetime) or r.expiry.utcoffset() is None:
            raise RefusedToSign("refused to sign: the Rfq's expiry is not a datetime with a timezone")
        elif served != _ms(r.expiry):
            raise RefusedToSign(f"refused to sign: the RFQ settles at {_day(served)}, not at the Rfq's expiry "
                                f"({_day(_ms(r.expiry))})")
    elif isinstance(own, timedelta):
        latest = int(now_ms) + own // MS
        if served > latest:
            raise RefusedToSign(f"refused to sign: the RFQ settles at {_day(served)}, after your expiry bound "
                                f"({_day(latest)})")
    else:
        want = _ms(own) if isinstance(own, datetime) else own
        if served != want:
            raise RefusedToSign(f"refused to sign: the RFQ settles at {_day(served)}, not at your expiry ({_day(want)})")


def maker_terms(seat: str, r: Rfq, chain: str, rate: Decimal, now_ms: float,
                premium_bps: int = 0, expiry: Any = None) -> dict:
    """Build the seat's half of ``r``. Refuse to sign when a served term differs from the maker's terms."""
    d = r.raw
    if r.kind != "open":
        raise BadRequest("a close RFQ takes a price-only quote; send_quote() quotes open RFQs only")
    if d.get("chain") != chain:
        raise BadRequest(f"the RFQ is on {clean(d.get('chain'), 40)}; this client signs for {chain}")
    if r.own:
        raise BadRequest("this is your own RFQ; a seat does not quote its own RFQ")
    if not e7.pair_text_ok(r.pair):
        raise RefusedToSign("refused to sign: the RFQ names no AAA/BBB pair")
    side = d.get("side")
    if isinstance(side, bool) or side not in (1, -1):
        raise RefusedToSign("refused to sign: the RFQ names no side for this seat")
    notional = d.get("notional")
    try:
        if not isinstance(notional, str) or Decimal(notional) <= 0:
            raise ValueError
        e7.scaled6(notional)
    except (ValueError, ArithmeticError):
        raise RefusedToSign("refused to sign: the RFQ's notional cannot be read") from None
    premium = _int(d.get("premium_bps", 0))
    if premium is None or not -32_768 <= premium <= 32_767:
        raise RefusedToSign("refused to sign: the RFQ's premium_bps cannot be read")
    if premium != premium_bps:
        raise RefusedToSign(f"refused to sign: the RFQ's premium is {premium} bps, not your premium_bps "
                            f"({premium_bps} bps)")
    served = _int(d.get("expiry"))
    if served is None or served <= now_ms:
        raise RefusedToSign("refused to sign: the RFQ's expiry is not in the future")
    _check_expiry(r, served, expiry, now_ms)
    return {
        "seat": seat, "pair_id": e7.h0x(e7.pair_id(r.pair)), "side": side, "notional": notional,
        "rate": _plain(rate), "premium_bps": premium, "expiry": served,
    }


def nonce_for(seat: str, client_quote_id: str) -> int:
    """Return the low 64 bits of keccak256(seat ‖ client_quote_id), the nonce when DERIVE_MAKER_NONCE is off."""
    return int.from_bytes(keccak(bytes.fromhex(seat[2:]) + client_quote_id.encode())[-8:], "big")


def send(c: "Client", r: Any, rate: Any, client_quote_id: str | None,
         premium_bps: Any = 0, expiry: Any = None) -> MakerQuote:
    """Sign and post a binding quote on ``r``. Later quotes on the RFQ reuse its leg, so the leg fills once."""
    if not isinstance(r, Rfq):
        raise BadRequest("send_quote() takes an Rfq from rfqs() or rfq()")
    if r.collateral is not None:
        raise RefusedToSign("Collateral execution is unavailable")
    _collateral.refuse_execution(r.raw)
    if r.test_request:
        from ._test_requests import validate

        try:
            validate(r.raw, c.chain_key, c._clock(), maker=True, event=r.status is None,
                     require_reference=False)
            if (r.pair != _slash(r.raw["pair"]) or r.notional != dec(r.raw["notional"])
                    or r.side != "sell" or r.kind != "open"):
                raise BadAnswer("the test request differs from its displayed terms")
        except BadAnswer as e:
            raise RefusedToSign(str(e)) from None
    rate = _rate(rate)
    own_terms(premium_bps, expiry)
    cqid = client_quote_id
    if cqid is not None and (not isinstance(cqid, str) or not 0 < len(cqid) <= 128
                             or not all(" " <= ch <= "~" for ch in cqid)):
        raise BadRequest("client_quote_id is 1 to 128 printable ASCII characters")
    if cqid is None and not e7.DERIVE_MAKER_NONCE:
        cqid = f"sdk-q-{secrets.token_hex(8)}"
    b = c._binder()
    now = c._clock()
    d = r.raw
    terms = maker_terms(c.address, r, c.chain_key, rate, now * 1000, premium_bps, expiry)
    taker_ref, qe_max = _word(d.get("taker_ref")), _int(d.get("quote_expiry_max"))
    if taker_ref is None or qe_max is None:
        raise RefusedToSign("refused to sign: the RFQ names no taker_ref or quote_expiry_max")
    for rid in [rid for rid, leg in c._legs.items() if e7.leg_id_tail(leg) < now]:
        del c._legs[rid]
    leg_id = c._legs.get(r.rfq_id)
    if leg_id is None or e7.leg_id_tail(leg_id) < now + QUOTE_MIN_LIFE:
        if qe_max < now + QUOTE_MIN_LIFE:
            raise QuoteLost(f"under {QUOTE_MIN_LIFE} s of the RFQ's quote window is left; nothing signed",
                            reason="expired")
        leg_id = e7.leg_id_for(secrets.token_bytes(24), qe_max)
    end = e7.leg_id_tail(leg_id)
    if end > now + QUOTE_WINDOW or end > qe_max:
        raise RefusedToSign("refused to sign: the quote end is past the RFQ's quote_expiry_max, or more than "
                            f"{QUOTE_WINDOW} s ahead")
    if end != qe_max:
        raise RefusedToSign("refused to sign: the leg id's quote end is not the RFQ's quote_expiry_max")
    nonce = e7.maker_nonce(leg_id) if e7.DERIVE_MAKER_NONCE else nonce_for(c.address, cqid)
    salt = e7.h0x(secrets.token_bytes(32))
    half = dict(terms, leg_id=leg_id, nonce=str(nonce), quote_expiry=end)
    try:
        digest = e7.quote_digest(b.sep, e7.leg_words(half), salt, taker_ref)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise RefusedToSign("refused to sign: the Quote cannot be encoded") from None
    body: dict[str, Any] = {"rate": half["rate"], "leg_id": leg_id, "salt": salt}
    if not e7.DERIVE_MAKER_NONCE:
        body["nonce"] = str(nonce)
    if not e7.DROP_QUOTE_EXPIRY:
        body["quote_expiry"] = end
    if cqid is not None:
        body["client_quote_id"] = cqid
    body["sig"] = "0x" + bytes(c._account.unsafe_sign_hash(digest).signature).hex()
    c._legs[r.rfq_id] = leg_id
    # Send the same signed body again on a collateral refusal that /balance free covers, until the RFQ closes.
    last = r.closes_at.timestamp() if r.closes_at is not None else end
    try:
        q = c._screen_again(lambda: c._gw.request("POST", f"/rfqs/{r.rfq_id}/quotes", body=body), "maker",
                            min(last, end))
    except LegIdTaken:
        c._legs.pop(r.rfq_id, None)
        raise
    except LegLive as e:
        # The next quote reuses the seat's live leg while that leg has enough life left.
        live = _word(e.leg_id)
        if live is not None and e7.leg_id_tail(live) >= now + QUOTE_MIN_LIFE:
            c._legs[r.rfq_id] = live
        else:
            c._legs.pop(r.rfq_id, None)
        raise
    try:
        quote_id = _word(q["quote_id"])
        echo_rate = e7.scaled6(q["rate"])
        leg_hash, echo_leg = q.get("leg_hash"), q.get("leg_id")
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise BadAnswer("the quote answer cannot be read") from None
    if quote_id is None:
        raise BadAnswer("the quote answer names no quote_id")
    if q.get("rfq_id") is not None and str(q["rfq_id"]).lower() != r.rfq_id:
        raise BadAnswer("the quote answer names another RFQ")
    if (echo_rate != e7.scaled6(half["rate"]) or (leg_hash is not None and str(leg_hash).lower() != e7.h0x(digest))
            or (echo_leg is not None and str(echo_leg).lower() != leg_id)):
        raise BadAnswer("the gateway rested a quote other than the one signed")
    log.info("rfq %s: quoted %s, binding until %s", r.rfq_id, half["rate"], utc(end))
    return MakerQuote(
        rfq_id=r.rfq_id, quote_id=quote_id, pair=r.pair, side="buy" if half["side"] == 1 else "sell",
        notional=Decimal(half["notional"]), rate=rate, expiry=ms_to_dt(half["expiry"]),
        expires_at=ms_to_dt(_int(q.get("expires_at"))), client_quote_id=cqid, raw=q, leg=half, rfq=r,
    )


def drop(c: "Client", q: Any, leg_id: Any = None) -> Drop:
    """End the seat's binding leg on the RFQ and every quote on it."""
    if isinstance(q, MakerQuote):
        rfq_id, leg = q.rfq_id, _word(q.leg_id)
    elif isinstance(q, Rfq):
        rfq_id, leg = q.rfq_id, _word(leg_id) if leg_id is not None else c._legs.get(q.rfq_id)
    else:
        raise BadRequest("drop_quote() takes the MakerQuote that send_quote() returned, or an Rfq and leg_id=")
    if leg is None:
        raise BadRequest("leg_id is a 0x 32-byte hex word")
    try:
        a = c._gw.request("DELETE", f"/rfqs/{rfq_id}/quotes/{leg}")
    except UnknownOrEnded:
        if c._legs.get(rfq_id) == leg:
            del c._legs[rfq_id]
        raise
    if a.get("dropped") is not True or (a.get("leg_id") is not None and str(a["leg_id"]).lower() != leg):
        raise BadAnswer("the drop answer does not name this leg")
    if c._legs.get(rfq_id) == leg:
        del c._legs[rfq_id]
    log.info("rfq %s: leg %s dropped", rfq_id, leg)
    return Drop(rfq_id=rfq_id, leg_id=leg, at=ms_to_dt(_int(a.get("at_ms"))), raw=a)


def _accepted(c: "Client", q: MakerQuote, end: float, poll: float) -> None:
    """Wait for the accept. Read the RFQ view every third poll, because the taker shares its rate limit. A view
    that reads the quote as lost is checked on ``GET /trades``; until an event there says so, the wait goes on."""
    tape = RoundTape(c, q.rfq.seq or 0, lambda kind, d: _quote_word(q, kind, d))
    n, why = -1, None
    while True:
        n += 1
        if n % 3 == 0 or c._clock() >= end:
            try:
                view = c._gw.request("GET", f"/rfqs/{q.rfq_id}")
            except TRANSIENT:
                view = None
            if view is not None:
                if own_status(view, q.quote_id) == "accepted":
                    return
                why = lost(view, q.quote_id)
                said, ended = None, _past_end(c, q)  # before the read: the tape read after it holds every accept
                if why == "dropped" and str(view.get("status") or "").lower() in LIVE:
                    said = "lost"  # the RFQ still takes quotes, so it holds no accept
                elif why is not None:
                    said = tape.read(end)
                if said == "won":
                    return
                if said == "lost" or (said == "cancelled" and ended):
                    raise QuoteLost(LOST[why], reason=why, details={"rfq_id": q.rfq_id})
        if c._clock() >= end:
            if why is not None:
                raise QuoteLost("the RFQ ended, and GET /trades does not say yet whether your quote was accepted; "
                                "call confirm() again", reason="timeout", details={"rfq_id": q.rfq_id})
            raise QuoteLost("no accept before the wait ended", reason="timeout", details={"rfq_id": q.rfq_id})
        c._sleep(poll)


def _quote_word(q: MakerQuote, kind: Any, d: dict) -> str | None:
    """Return what one tape event says of the quote, for ``RoundTape``."""
    def names(key: str, word: Any) -> bool:
        return word is not None and str(d.get(key) or "").lower() == str(word).lower()

    if not names("rfq_id", q.rfq_id):
        return None
    if kind == "rfq.accepted":  # only the winning maker reads it
        return "won" if names("quote_id", q.quote_id) else "lost"
    if kind == "rfq.expired" or (kind == "quote.dropped" and names("leg_id", q.leg_id)) or (
            kind == "quote.expired" and names("quote_id", q.quote_id)):
        return "lost"
    return "cancelled" if kind == "rfq.cancelled" else None


def _past_end(c: "Client", q: MakerQuote) -> bool:
    """Return True once READ_AFTER_END s have passed since the quote's end."""
    from .client import READ_AFTER_END
    return q.expires_at is not None and c._clock() >= q.expires_at.timestamp() + READ_AFTER_END


def own_status(view: dict, quote_id: str) -> str:
    """Return the status of the seat's quote ``quote_id`` in an RFQ view, or "" when absent."""
    mine = next((q for q in view.get("quotes") or [] if isinstance(q, dict)
                 and str(q.get("quote_id") or "").lower() == quote_id), None)
    return str(mine.get("status") or "").lower() if mine else ""


def lost(view: dict, quote_id: str) -> str | None:
    """Return why the view reads the quote as lost, or None. A maker's view lists its quotes only."""
    own = own_status(view, quote_id)
    if own == "accepted":
        return None
    st = str(view.get("status") or "").lower()
    if st == "cancelled":
        return "cancelled"
    if st in AFTER_ACCEPT:
        won = any(isinstance(q, dict) and str(q.get("status") or "").lower() == "accepted"
                  for q in view.get("quotes") or [])
        return "dropped" if won else "another_maker"
    if st == "expired" or own == "expired":
        return "expired"
    if own == "dropped":
        return "dropped"
    return None


def confirm(c: "Client", q: Any, timeout: float | None, poll: float, wait: float | None = None) -> Trade:
    """Wait for the accept until ``timeout`` (default: the RFQ's close plus 5 s), then read the trade."""
    if not isinstance(q, MakerQuote):
        raise BadRequest("confirm() takes the MakerQuote that send_quote() returned")
    now = c._clock()
    if timeout is None:
        closes = q.rfq.closes_at.timestamp() if q.rfq.closes_at else now + 120
        end = max(closes, now) + 5
    else:
        end = now + max(float(timeout), 0.0)
    _accepted(c, q, end, poll)
    log.info("rfq %s: accepted; the quote binds, nothing more to sign", q.rfq_id)
    rec = {"rfq_id": q.rfq_id, "end": 0, "seq": q.rfq.seq or 0, "said": None, "held": False, "sure": False,
           "accepted": True}

    def read() -> dict:
        view = c._gw.request("GET", f"/rfqs/{q.rfq_id}")
        if not isinstance(view, dict) or view.get("trade_status"):
            return view
        word = c._tape_word(rec, False)  # an ended view can name no trade status: GET /trades does
        return view if word is None else dict(view, trade_status=word, trade_provisional=rec["held"],
                                              trade_final=rec["sure"])

    status, view = c._settle(read, "trade_status", wait)
    tx = _word(view.get("trade_tx"))
    log.info("rfq %s %s: tx %s", q.rfq_id, status, tx)
    return Trade(status=status, rfq_id=q.rfq_id, quote_id=q.quote_id, pair=q.pair, side=q.side,
                 notional=q.notional, rate=q.rate, tx=tx, raw=view, provisional=_provisional(view),
                 final=_final(view))


def live(c: "Client", price: Any, seconds: Any, out: Any) -> list[Trade]:
    """Run ``Client.quote_live``: quote new RFQs, follow each quote to its end, drop live quotes on exit."""
    if not callable(price):
        raise BadRequest("price is a function: price(rfq) returns a rate, or None to pass")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 0 < seconds < float("inf"):
        raise BadRequest("seconds is a number of seconds above 0")
    if out is not None and not callable(out):
        raise BadRequest("log is a function that takes one line, or None")

    def say(*values: Any) -> None:
        if out is not None:
            out(" ".join([datetime.fromtimestamp(c._clock()).strftime("%H:%M:%S"), *(str(v) for v in values)]))

    def closed(q: MakerQuote) -> bool:
        end = q.rfq.closes_at
        return end is not None and datetime.fromtimestamp(c._clock(), timezone.utc) > end + LIVE_DROP_AFTER

    def drop_live(q: MakerQuote) -> bool:
        try:
            c.drop_quote(q)
        except CrxError:  # unknown_or_ended too: an ended RFQ can hold an accept
            return False
        return True

    def post(r: Rfq, rate: Any) -> MakerQuote | None:
        rid = r.rfq_id[:10]
        try:
            return c.send_quote(r, rate)
        except TRANSIENT as e:
            # With no answer the quote may rest on the book, so drop its leg.
            say("no answer", rid, e.code)
            try:
                c.drop_quote(r)
            except (UnknownOrEnded, BadRequest):
                pass
            except AlreadyAccepted:
                say("accepted", rid, "read positions()")
            except CrxError as e2:
                say("not dropped", rid, e2.code)
        except CrxError as e:
            say("not quoted", rid, e.code)
        return None

    quotes: dict[str, MakerQuote] = {}
    opened: list[Trade] = []
    try:
        say(c.address)
        events = c.trades(market=True)
        after = events[-1].seq if events else None
        end = c._clock() + seconds
        while c._clock() < end:
            try:
                for r in c.rfqs(after=after, wait=LIVE_READ_S):
                    after = r.seq or after
                    rid = r.rfq_id
                    rate = price(r)
                    say("rfq", rid[:10], pair_label(r.pair), r.side, r.notional, "pass" if rate is None else rate)
                    if rate is not None and rid not in quotes:
                        q = post(r, rate)
                        if q is not None:
                            quotes[rid] = q
                            say("quoted", rid[:10], q.rate)
            except TRANSIENT as e:
                say("read dropped", e.code)
                c._sleep(1.0)

            for rid, q in list(quotes.items()):
                try:
                    t = c.confirm(q, timeout=0, wait=c._settle_wait)  # the next round reads it again
                except QuoteLost as e:
                    if e.reason == "timeout" and (not closed(q) or not drop_live(q)):
                        continue
                    say("lost", rid[:10], e.reason)
                    del quotes[rid]
                    continue
                except CrxError as e:
                    say("read failed", rid[:10], e.code)
                    continue
                if t.status in ("pending", "sending"):
                    continue
                say("trade", rid[:10], pair_label(t.pair), t.side, t.notional, t.rate, t.status)
                del quotes[rid]
                if t.status == "open":
                    opened.append(t)
    finally:
        for q in quotes.values():
            if not drop_live(q):
                say("not dropped", q.rfq_id[:10], "read positions()")
    return opened


def preview(c: "Client", r: Rfq, rate: Any) -> dict:
    """Build unsigned terms for the local simulator. No signature or network request."""
    import sqlite3
    from contextlib import closing

    if not c._gw.collateral_tape or not r.collateral or r.collateral != r.raw.get("collateral"):
        raise BadRequest("A collateral RFQ and the v1 profile are required")
    now = c._clock()
    seat = c.account or ""
    terms = _collateral.context(r.raw, True)
    end = _int(r.raw.get("quote_expiry_max"))
    if (not _quotable(r, c.chain_key, now * 1000) or not end or not now < end <= now + QUOTE_WINDOW
            or r.rfq_id != r.raw.get("rfq_id") or r.pair != _slash(r.raw.get("pair"))):
        raise BadRequest("The collateral RFQ is unavailable")
    half = maker_terms(seat, r, c.chain_key, _rate(rate), now * 1000, r.premium_bps or 0)
    c._state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = (seat, c.chain_key, terms["canonical_rfq_id"])
    with closing(sqlite3.connect(c._state_dir / "collateral-v1.sqlite")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS legs (seat, chain, id, token, pair, expiry, anchor, "
                   "PRIMARY KEY(seat, chain, id))")
        db.execute("DELETE FROM legs WHERE expiry <= ?", (int(now),))
        db.execute("INSERT OR IGNORE INTO legs VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (*identity, r.collateral, r.pair, end, e7.h0x(secrets.token_bytes(24))))
        token, pair, expiry, anchor = db.execute(
            "SELECT token, pair, expiry, anchor FROM legs WHERE seat=? AND chain=? AND id=?", identity).fetchone()
        if (token, pair, expiry) != (r.collateral, r.pair, end):
            raise BadAnswer("The maker leg terms changed")
        lid = _collateral.leg(terms, c.chain_key, "maker", seat, pair, anchor, end)
    return dict(half, **terms, leg_anchor=anchor, leg_id=lid, nonce=str(e7.maker_nonce(lid)), quote_expiry=end)
