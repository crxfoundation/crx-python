"""CRX Python SDK: quote, trade, deposit and withdraw on the CRX FX forwards venue; cancel a price as a guardian."""

from .client import NETWORKS, Client
from .errors import (
    AboveMax, AlreadyAccepted, AmountAboveCollateral, AuthError, BadAnswer, BadRequest, BelowMin, ConfigError,
    CrxError, Declined,
    DepositFailed, EarlierOutcome, InsufficientCollateral, LegIdTaken, LegLive, MarkUnavailable, MarketClosed,
    MarketPaused, NetworkError, NoQuotes, NotWhitelisted, OwnRoundOpen, PositionMatured, QuoteDropped, QuoteExpired,
    QuoteFillsFull, QuoteFormatOutdated, QuoteLost, QuoteNotYours, QuoteRejected, RateLimited, RateOutOfBand,
    RefusedToSign, Rejected, RfqCancelled, SeatCannotSign, SeatNotReady, SendUnknown, ServerError,
    ServiceUnavailable, TradeInFlight, TradeUnknown, TxFailed, UnknownOrEnded, WithdrawInProgress, WithdrawUnknown,
    NotGuardian,
    PqKeyRefused, PqSignatureInvalid, PqSignatureRequired,
)
from .guardian import Guardian
from ._pq import PqKey, generate_pq_key
from .models import (
    Ask, Balance, Close, Confirmation, ConfirmationPage, Deposit, Drop, Event, MakerQuote, Market, Position, Quote,
    Rfq, Trade, Viewer, Withdraw,
    pair_label,
)

__version__ = "0.6.2"

__all__ = [
    "Client", "Guardian", "NETWORKS", "__version__", "pair_label",
    "Ask", "Balance", "Close", "Confirmation", "ConfirmationPage", "Deposit", "Drop", "Event", "MakerQuote",
    "Market", "Position", "Quote", "Rfq",
    "Trade", "Viewer", "Withdraw",
    "CrxError", "AboveMax", "AmountAboveCollateral", "DepositFailed", "EarlierOutcome", "AlreadyAccepted", "AuthError",
    "BadAnswer",
    "BadRequest", "BelowMin", "ConfigError", "Declined", "MarkUnavailable", "PositionMatured", "RateOutOfBand",
    "InsufficientCollateral", "LegIdTaken", "LegLive", "MarketClosed", "MarketPaused", "NetworkError", "NoQuotes",
    "NotWhitelisted", "OwnRoundOpen", "QuoteDropped", "QuoteExpired", "QuoteFillsFull", "QuoteFormatOutdated",
    "QuoteLost", "QuoteNotYours", "QuoteRejected", "RateLimited", "RefusedToSign", "Rejected", "RfqCancelled",
    "SeatCannotSign", "SeatNotReady", "SendUnknown", "ServerError", "ServiceUnavailable",
    "TradeInFlight", "TradeUnknown", "TxFailed", "UnknownOrEnded", "WithdrawInProgress", "WithdrawUnknown",
    "NotGuardian",
    "PqKeyRefused", "PqSignatureInvalid", "PqSignatureRequired", "PqKey", "generate_pq_key",
]
