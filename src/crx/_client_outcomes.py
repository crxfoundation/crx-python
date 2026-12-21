from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from .errors import CrxError, InsufficientCollateral, NoQuotes, RfqCancelled, ServerError, clean
from .models import dec

# Server text of the 409 on POST /withdraw while the gateway has not read the latest settlement.
UNREAD_SETTLEMENT = "the latest settlement is not read yet"
OPEN_STATUSES = ("open", "quoted")  # RFQ statuses that still take an accept
# Server text, lower case, of the 403 on POST /test-requests while the maker's collateral is not counted yet.
TEST_REQUEST_SHORT = "the account has insufficient available collateral for this test request."
# Reads the amount from the collateral 422 text when the body has no details['required'].
SCREEN_NEED = re.compile(r"does not cover the (\d+(?:\.\d+)?) USD")


def _said(view: Any) -> dict:
    """Return the gateway's ``outcome`` and ``message`` on an RFQ view, each when served."""
    out = {}
    if isinstance(view, dict):
        for key, limit in (("outcome", 64), ("message", 300)):
            v = view.get(key)
            if isinstance(v, str) and v.strip():
                out[key] = clean(v, limit)
    return out


def _no_quotes(text: str, view: Any, details: dict) -> NoQuotes:
    """Build ``NoQuotes`` from ``text`` and the gateway's outcome and message, when served."""
    said = _said(view)
    details.update(said)
    if "message" in said:
        text += f" ({said['outcome']}: {said['message']})" if "outcome" in said else f" ({said['message']})"
    return NoQuotes(text, details=details)


def _ended(view: dict, rfq_id: str) -> CrxError | None:
    """Return the error for an RFQ that ended, or None while it takes an accept."""
    st = view.get("status")
    if st is None or st in OPEN_STATUSES:
        return None
    details = {"rfq_id": rfq_id, "status": clean(st, 40)}
    if st != "cancelled":
        return _no_quotes(f"the RFQ is {clean(st, 40)}: it takes no accept", view, details)
    reason, message = view.get("reason"), view.get("message")
    reason = clean(reason, 64) if isinstance(reason, str) and reason else None
    message = clean(message, 300) if isinstance(message, str) and message else None
    details.update(reason=reason, message=message)
    if "outcome" in _said(view):
        details["outcome"] = _said(view)["outcome"]
    return RfqCancelled(message or f"the gateway cancelled the RFQ ({reason or 'no reason named'})", details=details)


def _live(row: Any, now_ms: float) -> bool:
    """True for a quote row that can still win: ``quoted`` and not past ``expires_at``."""
    return (isinstance(row, dict) and row.get("status") == "quoted" and isinstance(row.get("expires_at"), int)
            and not isinstance(row.get("expires_at"), bool) and row["expires_at"] > now_ms)


def _text(value: Any) -> str | None:
    """Return a served status word, cleaned, or None."""
    return clean(value, 40) if isinstance(value, str) and value else None


def _trade_word(view: Any) -> str:
    """Return the trade status an RFQ view shows, read from the RFQ status when none is served."""
    v = view if isinstance(view, dict) else {}
    ts, st = _text(v.get("trade_status")), _text(v.get("status"))
    if ts is None and st in ("opened", "settled"):
        return "open"
    if ts is None and st in ("expired", "cancelled"):
        return "refused"
    return ts or "pending"


def _answered(word: str) -> bool:
    """True when the accept has an answer: ``open`` or ``refused``. A ``pending`` trade can still be refused."""
    return word in ("open", "refused")


def _same(row: dict, held: dict) -> bool:
    """True when the /balance withdraw row stands at the held intent's nonce and amount."""
    try:
        return str(row.get("nonce")) == str(held["nonce"]) and Decimal(str(row.get("amount"))) == held["amount"]
    except (InvalidOperation, ValueError):
        return False


def _unread(e: CrxError) -> bool:
    """True for the 409 ``conflict`` of POST /withdraw while the gateway reads an older settlement."""
    return (e.status == 409 and (e.gateway_code or e.code) == "conflict"
            and str(e.details.get("error") or e).removeprefix("conflict: ").startswith(UNREAD_SETTLEMENT))


def _short_said(e: CrxError) -> str | None:
    """Return the gateway's text when ``e`` is the 403 ``TEST_REQUEST_SHORT`` refusal, else None."""
    if e.status != 403 or (e.gateway_code or "forbidden") != "forbidden":
        return None
    for text in (e.details.get("error"), str(e)):
        said = str(text or "").strip()
        if said.lower().startswith("forbidden:"):
            said = said[len("forbidden:"):].strip()
        if said.lower() == TEST_REQUEST_SHORT:
            return said
    return None


def _uncounted(e: CrxError) -> CrxError | None:
    """Return the error to raise for a test request refused on uncounted maker collateral, else None."""
    if isinstance(e, InsufficientCollateral):
        return e if e.details.get("side") == "maker" else None
    if isinstance(e, ServerError):
        return e if e.gateway_code == "collateral_unverified" else None
    said = _short_said(e)
    if said is None:
        return None
    return InsufficientCollateral(said, status=e.status, details={**e.details, "side": "maker"},
                                  gateway_code=e.gateway_code)


def _screen_need(e: CrxError, side: str) -> Decimal | None:
    """Return the USD amount the collateral 422 names for ``side`` (``taker`` or ``maker``), else None."""
    if not isinstance(e, InsufficientCollateral) or e.status != 422 or e.details.get("side", side) != side:
        return None
    need = dec(e.details.get("required"))
    if need is None:
        for text in (e.details.get("error"), str(e)):
            m = SCREEN_NEED.search(str(text or ""))
            if m:
                need = dec(m.group(1))
                break
    return need if need is not None and need.is_finite() and need > 0 else None


def _clears(e: CrxError) -> bool:
    """True for a POST /withdraw refusal that clears with time."""
    return (e.status == 409 and (e.gateway_code or e.code) == "trade_in_flight") or _unread(e)


def _past_held_check(e: CrxError) -> bool:
    """True for a POST /withdraw refusal the gateway gives only after it found no held item."""
    code, d = e.gateway_code or e.code, e.details
    if e.status == 409 and code == "withdraw_in_progress":
        return True
    if e.status == 409 and code == "conflict":
        return not _unread(e)
    return e.status == 422 and ("expected" in d and "got" in d or "free" in d and "requested" in d)


def _refused(e: CrxError) -> dict:
    """Summarize a refused post: code, HTTP status, message and any retry time."""
    out = {"code": e.code, "status": e.status, "message": str(e)}
    out.update({k: e.details[k] for k in ("retry_after_secs", "time_utc") if k in e.details})
    return out
