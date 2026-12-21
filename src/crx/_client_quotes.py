from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from . import _collateral
from . import _settle
from .errors import (
    AboveMax, BadAnswer, BadRequest, BelowMin, CrxError, InsufficientCollateral, MarketPaused, NetworkError,
    ServerError,
)
from .models import Quote, ms_to_dt, pair_label
from ._client_values import log, _amount, _wait, _word, _plain, _pair, _check_client_id, _side
from ._client_outcomes import _no_quotes, _ended, _live, _screen_need

OPEN_TIMEOUT = 30.0  # POST /rfqs answers only after the 10 s quote window
SCREEN_AGAIN_S = 15.0  # between sends refused for collateral that /balance free covers
SCREEN_WAIT = 600.0  # default collateral_wait of quote() and ask()


def _open(
    self, pair: str, side: str, notional: Any, settles: Any, expiry: datetime | timedelta | int | None,
    premium_bps: int, client_rfq_id: str | None, wait: bool, collateral_wait: Any = SCREEN_WAIT,
    collateral: object = _collateral.UNSET,
) -> tuple[dict, dict]:
    """Check the terms, POST /rfqs, and return the RFQ's terms and the gateway's answer."""
    self._need_seat()
    token = _collateral.choice(collateral)
    if token and self.network == "mainnet":
        raise BadRequest("Collateral v1 requires a development network")
    collateral_wait = _wait(collateral_wait)
    if client_rfq_id is not None:
        _check_client_id(client_rfq_id)
    slash, compact = _pair(pair)
    side = _side(side)
    amount = _amount(notional, "notional")
    m = self.market(slash)
    if m.paused:
        raise MarketPaused(f"{pair_label(slash)} is paused", details={"pair": slash})
    if m.min_notional is not None and amount < m.min_notional:
        raise BelowMin(f"minimum notional on {pair_label(slash)} is {m.min_notional}",
                       details={"min": str(m.min_notional)})
    if m.max_notional is not None and amount > m.max_notional:
        raise AboveMax(f"maximum notional on {pair_label(slash)} is {m.max_notional}",
                       details={"max": str(m.max_notional)})
    now, t0 = datetime.now(timezone.utc), self._clock()
    if settles is not None and expiry is not None:
        raise BadRequest("pass settles or expiry, not both", details={"field": "settles"})
    if expiry is None:
        expiry = _settle.settlement(settles, m, now)  # raises when settles is missing
    if isinstance(expiry, timedelta):
        expiry = now + expiry
    if isinstance(expiry, datetime):
        if expiry.tzinfo is None:
            raise BadRequest("expiry needs a timezone, e.g. datetime(..., tzinfo=timezone.utc)")
        expiry_ms = int(expiry.timestamp() * 1000)
    elif isinstance(expiry, int) and not isinstance(expiry, bool):
        expiry_ms = expiry
    else:
        raise BadRequest("expiry is a datetime, a timedelta or unix ms")
    if isinstance(premium_bps, bool) or not (isinstance(premium_bps, int) and -10_000 <= premium_bps <= 10_000):
        raise BadRequest("premium_bps is an integer from -10000 to 10000")
    req = {
        "chain": self.chain_key, "pair": compact, "side": side, "notional": _plain(amount),
        "expiry": expiry_ms, "client_rfq_id": client_rfq_id or f"sdk-{uuid.uuid4().hex[:12]}",
    }
    if token:
        req["collateral"] = token
    if premium_bps:
        req["premium_bps"] = premium_bps
    if not wait:
        req["wait"] = False  # else the gateway answers only after the quote window
    sent = []

    def send() -> Any:
        # A resend keeps the settlement time; it must still clear the shortest tenor and the open margin.
        if sent and settles is not None:
            _settle.settlement(settles, m, now + timedelta(seconds=self._clock() - t0))
        sent.append(True)
        return self._gw.request("POST", "/collateral/rfqs" if token else "/rfqs", body=req,
                                collateral=bool(token),
                                timeout=max(self._gw._timeout, OPEN_TIMEOUT) if wait else None)

    try:
        r = self._screen_again(send, "taker", self._clock() + collateral_wait)
    except (NetworkError, ServerError, BadAnswer) as error:
        if token:
            error.details["client_rfq_id"] = req["client_rfq_id"]
        raise
    expiry_ms = req["expiry"]
    rfq_id, leg_id, qe_max = _word(r.get("rfq_id")), _word(r.get("leg_id")), r.get("quote_expiry_max")
    if rfq_id is None or leg_id is None or type(qe_max) is not int:
        raise BadAnswer("/rfqs sent an answer this SDK cannot read")
    closes_at = r.get("closes_at") if type(r.get("closes_at")) is int else None
    log.info("rfq %s opened: %s %s %s", rfq_id, slash, side, _plain(amount))
    rfq = {"rfq_id": rfq_id, "leg_id": leg_id, "quote_expiry_max": qe_max, "pair": slash, "side": side,
           "notional": _plain(amount), "expiry": expiry_ms, "premium_bps": premium_bps,
           "max_premium_bps": m.max_premium_bps, "closes_at": closes_at}
    terms = _collateral.context(r, bool(token))
    if terms.get("collateral") != token:
        raise BadAnswer("The RFQ did not echo the requested collateral")
    rfq.update(terms)
    return rfq, r


def _screen_again(self, send: Callable[[], Any], side: str, end: float) -> Any:
    """Call ``send()`` again while the collateral screen refuses an amount that /balance free covers."""
    while True:
        try:
            return send()
        except InsufficientCollateral as e:
            need = _screen_need(e, side)
            if need is None or self._clock() + SCREEN_AGAIN_S > end:
                raise
            try:
                free = self.balance().free
            except CrxError as read:
                raise e from read
            if free is None or not free.is_finite() or free < need:
                raise e
            log.info("%s refused for collateral that /balance free %s covers (%s USD); sending again in %g s",
                     side, free, need, SCREEN_AGAIN_S)
            self._sleep(SCREEN_AGAIN_S)


def _winner(self, rfq: dict, wait: float) -> Quote:
    """Return the winning quote on ``rfq``, polling for ``wait`` seconds at most."""
    return self._quote_of(rfq, self._await_quote(rfq["rfq_id"], wait, rfq))


def _quote_of(self, rfq: dict, q: dict) -> Quote:
    """Build a ``Quote`` from a quote row and the RFQ's own terms."""
    _collateral.echo(q, rfq)
    if "collateral" in rfq:
        _collateral.check_template(rfq, q.get("trade_template"), self.chain_key, self.account or "")
    try:
        return Quote(
            collateral=rfq.get("collateral"),
            rfq_id=rfq["rfq_id"], quote_id=str(q["quote_id"]), pair=rfq["pair"], side=rfq["side"],
            notional=Decimal(rfq["notional"]), rate=Decimal(str(q["rate"])), expiry=ms_to_dt(rfq["expiry"]),
            expires_at=ms_to_dt(q.get("expires_at")), raw=q, rfq=rfq, expiry_ms=rfq["expiry"],
            closes_at=ms_to_dt(rfq.get("closes_at")),
        )
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise BadAnswer("the quote row cannot be read") from None


def _pick(self, view: dict, rfq_id: str) -> dict | None:
    """Return the gateway's live pick, else the best live quote, else None. Raise when the RFQ ended."""
    err = _ended(view, rfq_id)
    if err is not None:
        raise err
    now_ms = self._clock() * 1000
    pick = view.get("quote")
    if _live(pick, now_ms):
        return pick
    live = [q for q in view.get("quotes") or [] if _live(q, now_ms)]
    return live[0] if live else None


def _await_quote(self, rfq_id: str, wait: float, rfq: dict | None = None) -> dict:
    """Poll GET /rfqs/{id} until the gateway names a pick, or return the best live quote when ``wait`` ends."""
    deadline = self._clock() + max(float(wait), 0.0)
    while True:
        view = self._gw.request("GET", f"/rfqs/{rfq_id}", collateral="collateral" in (rfq or {}))
        _collateral.echo(view, rfq or {})
        if rfq and "collateral" in rfq and view.get("rfq_id") != rfq_id:
            raise BadAnswer("The collateral view names another RFQ")
        err = _ended(view, rfq_id)
        if err is not None:
            raise err
        if isinstance(view.get("quote"), dict):
            best = self._pick(view, rfq_id)
            if best is not None:
                return best
        if self._clock() >= deadline:
            best = self._pick(view, rfq_id)
            if best is not None:
                return best
            raise _no_quotes("no quote before the wait ended: the request is still open", view,
                             {"rfq_id": rfq_id})
        self._sleep(1.0)
