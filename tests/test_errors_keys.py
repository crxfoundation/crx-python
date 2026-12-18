
import copy
import pickle
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import crx
from crx.errors import RETRY_AFTER_MAX, from_gateway, retry_after_secs
from crx.signer import LocalSigner

from .conftest import BASE, RPC


CODES = [
    (409, {"code": "market_paused", "error": "paused", "details": {"pair": "USD/JPY"}}, crx.MarketPaused, "market_paused"),
    (400, {"code": "notional_below_minimum", "error": "min", "details": {"min": "10000"}}, crx.BelowMin, "below_min"),
    (400, {"code": "pool_min_notional", "error": "min"}, crx.BelowMin, "below_min"),
    (400, {"code": "notional_above_maximum", "error": "max"}, crx.AboveMax, "above_max"),
    (409, {"code": "pool_cap", "error": "cap"}, crx.AboveMax, "above_max"),
    (409, {"code": "rejected", "error": "no", "details": {"reject_code": "rj_0011223344556677"}}, crx.Rejected, "rejected"),
    (409, {"code": "own_round_open", "error": "open", "details": {"until": 1}}, crx.OwnRoundOpen, "own_round_open"),
    (403, {"code": "not_whitelisted", "error": "no"}, crx.NotWhitelisted, "not_whitelisted"),
    (400, {"code": "seat_not_ready", "error": "no"}, crx.SeatNotReady, "seat_not_ready"),
    (422, {"code": "insufficient_collateral", "error": "no"}, crx.InsufficientCollateral, "insufficient_collateral"),
    (409, {"code": "withdraw_in_progress", "error": "one withdraw at a time"}, crx.WithdrawInProgress,
     "withdraw_in_progress"),
    (409, {"code": "trade_in_flight", "error": "a trade is opening"}, crx.TradeInFlight, "trade_in_flight"),
    (410, {"code": "quote_expired", "error": "gone"}, crx.QuoteExpired, "quote_expired"),
    (410, {"error": "gone"}, crx.QuoteExpired, "quote_expired"),
    (429, {"code": "rate_limited", "error": "slow", "details": {"retry_after_secs": 2}}, crx.RateLimited, "rate_limited"),
    (429, {"error": "slow down"}, crx.RateLimited, "rate_limited"),
    (409, {"code": "quote_dropped", "error": "dropped", "details": {"best": None}}, crx.QuoteDropped, "quote_dropped"),
    (409, {"code": "quote_not_yours", "error": "not yours"}, crx.QuoteNotYours, "quote_not_yours"),
    (409, {"error": "quote_not_yours"}, crx.QuoteNotYours, "quote_not_yours"),
    (409, {"code": "leg_id_taken", "error": "held"}, crx.LegIdTaken, "leg_id_taken"),
    (409, {"code": "leg_live", "error": "live", "details": {"leg_id": "0x01"}}, crx.LegLive, "leg_live"),
    (409, {"code": "quote_fills_full", "error": "full"}, crx.QuoteFillsFull, "quote_fills_full"),
    (409, {"code": "already_accepted", "error": "taken", "details": {"trade_id": None}}, crx.AlreadyAccepted, "already_accepted"),
    (404, {"code": "unknown_or_ended", "error": "no leg"}, crx.UnknownOrEnded, "unknown_or_ended"),
    (401, {"code": "unauthorized", "error": "who"}, crx.AuthError, "unauthorized"),
    (400, {"code": "viewer_invalid", "error": "no"}, crx.BadRequest, "bad_request"),
    (400, {"code": "quote_format_outdated", "error": "outdated"}, crx.QuoteFormatOutdated, "quote_format_outdated"),
    (403, {"code": "viewer_is_maker", "error": "no"}, crx.BadRequest, "bad_request"),
    (503, {"code": "viewers_unavailable", "error": "off"}, crx.ServerError, "server_error"),
    (502, {"code": "upstream", "error": "down"}, crx.ServerError, "server_error"),
    (409, {"code": "brand_new", "error": "x\x1b[31m"}, crx.CrxError, "brand_new"),
    # The outcome adds its class to a general code's class; a code with its own class keeps it.
    (422, {"code": "unprocessable_entity", "outcome": "insufficient_collateral", "error": "above free"},
     crx.AmountAboveCollateral, "bad_request"),
    (422, {"code": "insufficient_collateral", "outcome": "insufficient_collateral", "error": "no"},
     crx.InsufficientCollateral, "insufficient_collateral"),
    (409, {"code": "conflict", "outcome": "market_paused", "error": "held"}, crx.CrxError, "conflict"),
    (409, {"code": "conflict", "outcome": "expired", "error": "rfq is cancelled"}, crx.CrxError, "conflict"),
    (503, {"code": "upstream", "outcome": "insufficient_collateral", "error": "down"}, crx.ServerError, "server_error"),
    (409, {"code": "pq_key_revoked", "outcome": "auth_failed", "error": "revoked"}, crx.PqKeyRefused, "pq_key_revoked"),
    (409, {"code": "pq_key_exists", "outcome": "invalid_request", "error": "live key"}, crx.PqKeyRefused, "pq_key_exists"),
]


def test_gateway_codes_map_to_typed_errors():
    for status, body, cls, code in CODES:
        e = from_gateway(status, body, "")
        assert (type(e), e.code, e.status, e.outcome) == (cls, code, status, body.get("outcome")), body
        assert isinstance(e, crx.CrxError)
        e.outcome = "set by the caller"
        assert e.outcome == "set by the caller", body
    assert _SetsOutcomeFirst("m").outcome == "set by the caller"


class _SetsOutcomeFirst(crx.BadRequest):
    """A caller's subclass that sets ``outcome`` before ``super().__init__()``."""

    def __init__(self, message):
        self.outcome = "set by the caller"
        super().__init__(message)


def _frames_text(exc):
    """Return the error text and the SDK frames of its traceback, with their locals."""
    import traceback
    tb = exc.__traceback__
    while tb is not None and tb.tb_frame.f_code.co_filename == __file__:
        tb = tb.tb_next
    assert tb is not None, "the error did not come from the SDK"
    text = "".join(traceback.format_list(traceback.StackSummary.extract(traceback.walk_tb(tb), capture_locals=True)))
    return text + repr(exc.args) + str(exc)


INIT_REFUSALS = [  # Client() argument, words of the refusal
    (dict(network="nowhere"), "unknown network"),
    (dict(signer=object()), "one only"),
    (dict(network="mainnet"), "mainnet is off"),
    (dict(account="0x12"), "account is not a wallet address"),
] + [(dict(keepalive=bad), "keepalive is None, or 1 to 10 s") for bad in (0.5, 11, True, "5")]


def test_client_init_refusals_hold_no_key(session, tmp_path, account, monkeypatch):
    """Each Client() refusal raises ConfigError, and no SDK frame, local or error text holds the key."""
    monkeypatch.delenv("CRX_ALLOW_MAINNET", raising=False)
    monkeypatch.chdir(tmp_path)
    key = account.key.hex()
    for kw, words in INIT_REFUSALS:
        with pytest.raises(crx.ConfigError, match=words) as ei:
            crx.Client(key=key, base_url=BASE, rpc_url=RPC, session=session, state_dir=tmp_path / "s", **kw)
        assert key.removeprefix("0x") not in _frames_text(ei.value), kw


NOW = datetime(2026, 9, 23, 14, 13, 20, tzinfo=timezone.utc)
RETRY_AFTER = [  # Retry-After value, seconds
    ("7", 7), ("Wed, 23 Sep 2026 14:13:50 GMT", 30), ("Wed, 23 Sep 2026 16:13:50 +0200", 30),
    ("Wed, 23 Sep 2026 14:13:50", 30), ("Wed, 23 Sep 2026 14:00:00 GMT", 0), ("9999999999", RETRY_AFTER_MAX),
    ("soon", None), (None, None),
]


def test_retry_after_reads_seconds_and_http_dates(monkeypatch):
    """A Retry-After date is read against the clock; a date with no zone is UTC."""
    monkeypatch.setattr(crx.errors, "time", SimpleNamespace(time=NOW.timestamp))
    for value, secs in RETRY_AFTER:
        assert retry_after_secs(value) == secs, value
    e = from_gateway(429, {"error": "slow down"}, retry_after="Wed, 23 Sep 2026 14:13:50 GMT")
    assert (type(e), e.retry_after, e.details["retry_after_secs"]) == (crx.RateLimited, 30, 30)


def test_a_local_signer_shows_its_address_only_and_cannot_be_copied(account):
    s = LocalSigner(account)
    assert repr(s) == f"LocalSigner({account.address.lower()})"
    for leak in (pickle.dumps, copy.deepcopy, copy.copy):
        with pytest.raises(TypeError, match="holds a key"):
            leak(s)
