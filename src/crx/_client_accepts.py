from __future__ import annotations

from ._bind import Binder, read_later
from . import _collateral
from .errors import (
    BadAnswer, CrxError, EarlierOutcome, MarkUnavailable, QuoteDropped, QuoteRejected, RefusedToSign,
    TradeUnknown, clean,
)
from .models import Quote, Trade, _final, _provisional
from ._client_values import log, _word
from ._client_outcomes import _live, _text, _trade_word, _answered

READ_AFTER_END = 120  # seconds past the quote end after which positions() is final
TRADES_KEPT = 64  # accepts a client remembers. One with no final answer is never dropped.


def _accept(self, quote: Quote, wait: float, *, hold: bool) -> Trade:
    """Run ``accept()``. With ``hold`` False, an earlier accept with no answer does not stop an accept on
        another RFQ: the test request worker takes each test request on its own."""
    if quote.collateral is not None:
        _collateral.check_template(quote.rfq, quote.raw.get("trade_template"), self.chain_key, self.account or "")
        raise RefusedToSign("Collateral execution is unavailable")
    _collateral.refuse_execution(quote.rfq, quote.raw)
    with self._trade_mx:
        if quote.rfq_id in self._rejected:
            raise QuoteRejected(f"rfq {quote.rfq_id} was rejected on this client; nothing signed. Request a "
                                "new quote", details={"rfq_id": quote.rfq_id})
        rec = self._accepts.get(quote.rfq_id)
        if rec is not None:
            return self._trade_again(rec, wait)
        if hold:
            self._earlier_trades()
        b = self._binder()
        rec = {"rfq_id": quote.rfq_id, "quote": quote, "end": quote.rfq["quote_expiry_max"], "final": False,
               "told": False, "raw": {}, "word": "pending", "tx": None, "provisional": False}
        self._accepts[quote.rfq_id] = rec
        self._keep_accepts()
        try:
            t, view = self._trade_once(b, quote, wait)
        except TradeUnknown:
            raise
        except MarkUnavailable as e:
            if not getattr(e, "after_sig", False):
                self._accepts.pop(quote.rfq_id, None)
            raise  # after a signature the gateway can keep the round: its status decides
        except CrxError:
            self._accepts.pop(quote.rfq_id, None)  # refused before anything was reserved
            raise
        rec.update(raw=t.raw, word=t.status, told=_answered(t.status), final=_final(view),
                   provisional=t.provisional, tx=t.tx)
        return t


def _trade_once(self, b: Binder, quote: Quote, wait: float) -> tuple[Trade, dict]:
    """Accept ``quote``. A ``QuoteDropped`` carries the best other live quote on the RFQ in ``.best``."""
    try:
        return self._take(b, quote, wait)
    except QuoteDropped as e:
        e.best = self._best_of(quote, e)
        raise


def _keep_accepts(self) -> None:
    """Drop the oldest accepts with an answer the caller read, past TRADES_KEPT."""
    for rid in [k for k, r in self._accepts.items() if r["told"]][: max(len(self._accepts) - TRADES_KEPT, 0)]:
        del self._accepts[rid]


def _trade_read(self, rec: dict) -> tuple[str, bool, dict]:
    """Read the accept ``rec`` once. Past its quote end, a view with no answer defers to ``positions()``."""
    rid, past = rec["rfq_id"], self._clock() >= rec["end"] + READ_AFTER_END
    try:
        view, read = self._gw.request("GET", f"/rfqs/{rid}"), True
    except CrxError:
        view, read = {}, False
    view = view if isinstance(view, dict) else {}
    word = _trade_word(view)
    if _answered(word) or not past:
        return word, _final(view), view
    try:
        mine = [p for p in self.positions() if p.rfq_id.lower() == rid.lower()]
    except CrxError:
        return word, False, view
    if mine:
        return _text(mine[0].status) or "pending", mine[0].final, view
    if read and _text(view.get("trade_status")) is None:
        return "refused", False, view
    return word, False, view


def _trade_again(self, rec: dict, wait: float) -> Trade:
    """Read the trade of an accept this client signed already, for ``wait`` s at most. Sign nothing."""
    q = rec["quote"]
    if rec["told"] and not rec["final"]:
        try:
            view = self._gw.request("GET", f"/rfqs/{rec['rfq_id']}")
        except CrxError:
            view = {}
        view = view if isinstance(view, dict) else {}
        if _text(view.get("trade_status")) is not None:
            word = _trade_word(view)
            rec.update(word=word, told=_answered(word), final=_final(view), provisional=_provisional(view),
                       tx=_word(view.get("trade_tx")) or rec.get("tx"))
    if not rec["told"]:
        deadline = self._clock() + wait
        while True:
            word, final, view = self._trade_read(rec)
            if _answered(word) or self._clock() >= deadline:
                break
            self._sleep(1.0)
        rec.update(word=word, told=_answered(word), final=final, provisional=_provisional(view),
                   tx=_word(view.get("trade_tx")) or rec.get("tx"))
    log.info("rfq %s: accept signed already; read %s, nothing signed", q.rfq_id, rec["word"])
    return Trade(status=rec["word"], tx=rec.get("tx"), raw=rec["raw"], rfq_id=q.rfq_id,
                 quote_id=q.quote_id, pair=q.pair, side=q.side, notional=q.notional, rate=q.rate,
                 provisional=rec.get("provisional", False), final=rec["final"])


def _earlier_trades(self) -> None:
    """Raise while an earlier accept has no answer, or once for an answer the caller has not read."""
    for rec in [r for r in self._accepts.values() if not r["told"]]:
        word, final, view = self._trade_read(rec)
        rid = rec["rfq_id"]
        if not _answered(word):
            raise TradeUnknown(f"the trade on rfq {rid} has no final answer yet; nothing signed for this "
                               "quote; " + read_later(rec["end"]), details={"rfq_id": rid, "status": word})
        rec.update(word=word, told=True, final=final, provisional=_provisional(view))
        if word != "refused":
            raise EarlierOutcome(f"the trade on rfq {rid} is {word}; nothing signed for this quote; "
                                 "call accept() again to take it", details={"rfq_id": rid, "status": word})


def _best_of(self, dropped: Quote, e: QuoteDropped) -> Quote | None:
    """Return the other live quote on the same RFQ that a ``QuoteDropped`` names, else None."""
    row = e.details.get("best")
    if not _live(row, self._clock() * 1000) or str(row.get("rfq_id") or dropped.rfq_id) != dropped.rfq_id:
        return None
    if str(row.get("quote_id")) == dropped.quote_id:
        return None
    try:
        return self._quote_of(dropped.rfq, row)
    except BadAnswer:
        return None


def _take(self, b: Binder, quote: Quote, wait: float) -> tuple[Trade, dict]:
    """Accept one quote and read the trade for ``wait`` s at most. Return the trade and the last view."""
    rfq = quote.rfq
    rfq_id = quote.rfq_id
    ask = {
        "pair": rfq["pair"], "side": 1 if rfq["side"] == "buy" else -1, "notional": rfq["notional"],
        "expiry": rfq["expiry"], "premium_bps": rfq["premium_bps"], "rate": quote.rate,
        "quote_expiry_max": rfq["quote_expiry_max"], "max_premium_bps": rfq.get("max_premium_bps"),
        "leg_id": rfq.get("leg_id"),
    }
    base = dict(rfq_id=rfq_id, quote_id=quote.quote_id, pair=quote.pair, side=quote.side,
                notional=quote.notional, rate=quote.rate)
    template = quote.raw.get("trade_template")
    r, t, _ = b.accept_trade(rfq_id, quote.quote_id, ask, template if isinstance(template, dict) else None,
                             rfq.get("closes_at"))
    log.info("rfq %s @ %s: trade signed and posted with the accept, nonce %s", rfq_id, quote.rate,
             clean(t["typed_data"]["message"]["ownNonce"]))
    status, view = self._settle(lambda: self._gw.request("GET", f"/rfqs/{rfq_id}"), "trade_status", wait)
    tx = _word(view.get("trade_tx"))
    log.info("rfq %s %s: tx %s", rfq_id, status, tx)
    return Trade(status=status, tx=tx, raw=r, provisional=_provisional(view), final=_final(view), **base), view
