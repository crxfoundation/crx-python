"""CRX Python SDK: quote, trade, deposit and withdraw on the CRX FX forwards venue; cancel a price as a guardian, or run
``crx.guard`` to cancel each price off the firm's own price; propose a change to a Safe."""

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
    AlreadyWaiting, ChainNotServed, ChangeNotNow, HashMismatch, NotDelegate, OwnerKeyRefused, SafeChanged,
    SafeNotIndexed, ServiceRefused,
)
from .guardian import Guardian
from .guardian_bot import guard
from .safe import SafeProposal, SafeProposer
from ._pq import PqKey, generate_pq_key
from .models import (
    Ask, Balance, Close, Confirmation, ConfirmationPage, Deposit, Drop, Event, MakerQuote, Market, Position, Quote,
    Rfq, Trade, Viewer, Withdraw,
    pair_label,
)

__version__ = "0.7.0"

__all__ = [
    "Client", "Guardian", "guard", "NETWORKS", "__version__", "pair_label",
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
    "SafeProposer", "SafeProposal", "AlreadyWaiting", "ChainNotServed", "ChangeNotNow", "HashMismatch", "NotDelegate",
    "OwnerKeyRefused", "SafeChanged", "SafeNotIndexed", "ServiceRefused",
]
