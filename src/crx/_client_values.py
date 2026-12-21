from __future__ import annotations

import logging
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any

from eth_utils import is_checksum_address, is_hex_address

from .errors import BadRequest, CrxError, clean
from .models import Position, Viewer, dec, _final, ms_to_dt, side_word

log = logging.getLogger("crx")


def _amount(value: Any, what: str = "amount") -> Decimal:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise BadRequest(f"{what} is not a number") from None
    if not d.is_finite() or d <= 0:
        raise BadRequest(f"{what} must be above zero")
    if d.scaleb(6) != d.scaleb(6).to_integral_value():
        raise BadRequest(f"{what} has more than 6 decimals")
    return d


def _wait(value: Any) -> float:
    """Return ``value`` as seconds: a finite number, 0 or more."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < float("inf"):
        raise BadRequest("wait is a number of seconds, 0 or more")
    return float(value)


def _address(value: Any, what: str, err: type[CrxError] = BadRequest) -> str:
    """Return a 0x wallet address in lower case. Refuse a bad checksum or the zero address."""
    s = value.strip() if isinstance(value, str) else ""
    body = s[2:]
    mixed = body not in (body.lower(), body.upper())
    if not (s[:2] == "0x" and is_hex_address(s)) or (mixed and not is_checksum_address(s)) or int(s, 16) == 0:
        raise err(f"{what} is not a wallet address")
    return s.lower()


def _viewer(v: dict) -> Viewer:
    by = v.get("granted_by")
    return Viewer(address=str(v.get("viewer") or "").lower(), granted_by=by.lower() if isinstance(by, str) else None,
                  granted_at=ms_to_dt(v.get("granted_at")), raw=v)


def _last(b: dict, key: str) -> dict:
    """Return ``/balance`` ``<key>.last``, or ``{}``."""
    d = b.get(key)
    last = d.get("last") if isinstance(d, dict) else None
    return last if isinstance(last, dict) else {}


def _nonce_reason(b: dict) -> str | None:
    """Return ``withdraw.nonce_reason`` from ``/balance``, or None when it is not a short string."""
    w = b.get("withdraw")
    r = w.get("nonce_reason") if isinstance(w, dict) else None
    return r if isinstance(r, str) and 0 < len(r) <= 64 else None


def _word(value: Any) -> str | None:
    """Return a 0x 32-byte hex word in lower case, or None."""
    s = value.lower() if isinstance(value, str) else ""
    return s if len(s) == 66 and s[:2] == "0x" and all(ch in "0123456789abcdef" for ch in s[2:]) else None


def _plain(d: Decimal) -> str:
    """Format a decimal with no exponent."""
    s = format(d, "f")
    return s.rstrip("0").rstrip(".") if "." in s else s


def _usdc(d: Decimal) -> str:
    """Format a USDC amount with 6 decimals, rounded down."""
    return format(d.quantize(Decimal("0.000001"), rounding=ROUND_DOWN), "f")


# A pair name a person reads -> the API code, letters only.
PAIR_ALIASES = {"USDCUSDT": "USDUST"}


def _pair(pair: str) -> tuple[str, str]:
    """Return ('USD/MXN', 'USDMXN') from USD/MXN, usdmxn or USD-MXN, and ('USD/UST', 'USDUST') from USDC/USDT."""
    s = "".join(ch for ch in str(pair).upper() if ch.isalpha())
    s = PAIR_ALIASES.get(s, s)
    if len(s) != 6:
        raise BadRequest(f"unknown pair {clean(pair, 20)!r}")
    return f"{s[:3]}/{s[3:]}", s


def _check_client_id(value: Any) -> None:
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or not all(" " <= ch <= "~" for ch in value):
        raise BadRequest("client_rfq_id must be 1 to 128 printable characters",
                         details={"field": "client_rfq_id", "max": 128})


def _side(side: str) -> str:
    s = str(side).strip().lower()
    if s not in ("buy", "sell"):
        raise BadRequest("side is 'buy' or 'sell'")
    return s


def _position(p: dict) -> Position:
    """Build a ``Position`` from a ``/positions`` row."""
    entry = dec(p.get("entry_price"))
    return Position(
        trade_id=str(p.get("trade_id")), rfq_id=str(p.get("rfq_id")), pair=str(p.get("pair")),
        side=side_word(p.get("side")), notional=dec(p.get("notional")), rate=dec(p.get("rate")),
        status=p.get("status"), raw=p, final=_final(p, "status", "final"),
        entry_price=entry if entry is not None else dec(p.get("rate")), mark_price=dec(p.get("mark_price")),
        mark_time=ms_to_dt(p.get("mark_time")), unrealized_pnl=dec(p.get("unrealized_pnl")),
        settles_at=ms_to_dt(p.get("settlement")),
    )
