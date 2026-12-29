"""A price guardian in one line: compare each waiting manual price with the owner's price and cancel one that sits
outside the tolerance.

    import crx
    crx.guard(5.98, 50, pair="USD/BRL", key_file="guardian.key")

    crx-guardian --key-file guardian.key --price USD/BRL=5.98 --tolerance-bp 50

Each pass reads the manual prices that wait for their write. For each one still in its wait, the bot gets the owner's
price of its pair, at the time of the CRX price when the source takes a time. A gap above ``tolerance_bp`` cancels
the price at once, with a reason that names both prices, the gap and the tolerance. A gap inside the tolerance leaves the price, and later passes compare it again while its wait
lasts. The bot uses the one power of the guardian role, the cancel of a manual price in its wait. A price the role
does not cover is reported in the log, never acted on. The Test venue is the default; Live needs ``live=True``.
"""

from __future__ import annotations

import argparse
import inspect
import logging
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

from ._chain import RpcError
from ._guardian_config import PAIRS
from .errors import BadRequest, ConfigError, CrxError, NotGuardian, clean
from .guardian import Guardian, Proposal, _new_york, check_cancellable

ANY_PAIR = "*"  # a mapping key: the price source of each pair the mapping does not name
FETCH_TIMEOUT_S = 5.0
MAX_TOLERANCE_BP = 10_000


@dataclass(frozen=True)
class Decision:
    """What one pass did with one waiting price.

    Attributes:
        action: ``"cancel"``; ``"keep"`` (inside the tolerance); ``"dry_run"`` (outside the tolerance, nothing
            sent); ``"no_price"`` (no owner price this pass; the next pass tries again); ``"failed"`` (the cancel
            failed; the next pass tries again while the wait lasts); ``"report"`` (outside the guardian role, no
            action); ``"skip"`` (no owner price is set for the pair); ``"late"`` (the wait is over).
        pair: The pair, or None for a price with no pair. ``kind``: as ``Proposal.kind``.
        price: The CRX price. ``firm``: the owner's price, or None. ``gap_bp``: |price - firm| / firm x 10,000 to
            0.1 bp, or None. ``tolerance_bp``: the tolerance of the bot.
        proposal: The waiting price. ``cancel_tx``: the cancel transaction, or None. ``reason_recorded``: True when
            CRX holds the reason of the cancel, else False or None. ``line``: the log line, or "" when the pass
            wrote none (a price kept on an earlier pass, or the same missing price again).
    """

    action: str
    pair: str | None
    kind: str
    price: Decimal
    firm: Decimal | None
    gap_bp: Decimal | None
    tolerance_bp: Decimal
    proposal: Proposal
    cancel_tx: str | None = None
    reason_recorded: bool | None = None
    line: str = ""


class _NoPrice(Exception):
    """No owner price this pass. The text says why; it never holds a URL."""


def _number(value: Any) -> Decimal | None:
    """``value`` as a Decimal above 0, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return None
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and d > 0 else None


def _text(d: Decimal) -> str:
    """``d`` with no exponent and no trailing zeros: 50, 5.98."""
    return f"{d.normalize():f}"


def _short(d: Decimal) -> str:
    """``d`` to 10 significant digits, as ``_text``: a long firm price keeps the cancel reason within its cap."""
    return _text(Decimal(format(d, ".10g")))


def _is_url(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(("https://", "http://"))


def _pair_name(name: Any) -> str:
    text = name.strip().upper() if isinstance(name, str) else ""
    row = next((r for r in PAIRS if text in (r["pair"].upper(), r["code"].upper())), None)
    if row is None:
        raise ConfigError(f"Unknown pair {clean(name, 20)!r}; pairs: {', '.join(r['pair'] for r in PAIRS)}.")
    return row["pair"]


def _source(value: Any, where: str) -> Decimal | str | Callable[..., Any]:
    if _is_url(value):
        url = value.strip()
        u = urlsplit(url.replace("{pair}", "USD/BRL").replace("{time}", "0"))
        if not (u.scheme == "https" and u.hostname) and not (
                u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1")):
            raise ConfigError(f"The price URL of {where} must be https.")
        return url
    if callable(value):
        return value
    n = _number(value)
    if n is None:
        raise ConfigError(f"The price of {where} is a number above 0, an https URL or a function.")
    return n


def _sources(price: Any, pair: Any) -> dict[str, Any]:
    """The price source of each pair; key ``ANY_PAIR`` serves each pair not named."""
    if isinstance(price, Mapping):
        if pair is not None:
            raise ConfigError("Set pair= with one price only, not with a mapping of prices.")
        if not price:
            raise ConfigError("The mapping of prices is empty.")
        out: dict[str, Any] = {}
        for name, value in price.items():
            key = ANY_PAIR if name == ANY_PAIR else _pair_name(name)
            out[key] = _source(value, "every pair" if key == ANY_PAIR else key)
        return out
    if pair is not None:
        name = _pair_name(pair)
        return {name: _source(price, name)}
    src = _source(price, "every pair")
    if isinstance(src, Decimal):
        raise ConfigError('A number price needs pair=, such as pair="USD/BRL".')
    return {ANY_PAIR: src}


def _takes_time(src: Any) -> bool:
    """True when a source gets the time of the price: a URL with ``{time}``, or a function that needs a second
    argument. A function that can be called with the pair alone, or whose signature cannot be read, gets the pair."""
    if isinstance(src, Decimal):
        return False
    if isinstance(src, str):
        return "{time}" in src
    try:
        # A decorator can supply arguments itself: its own signature decides, not the one of the function it wraps.
        sig = inspect.signature(src, follow_wrapped=False)
    except (TypeError, ValueError):
        return False
    return not _binds(sig, "pair") and _binds(sig, "pair", 0)


def _binds(sig: inspect.Signature, *args: Any) -> bool:
    try:
        sig.bind(*args)
    except TypeError:
        return False
    return True


def _shown(src: Any, timed: bool) -> str:
    """A source as the start line shows it: the number, the URL's host (a URL can hold an access token) or
    ``function``, and whether it gets the time of the price."""
    if isinstance(src, Decimal):
        return _text(src)
    name = "URL at " + (urlsplit(src).hostname or "?") if isinstance(src, str) else "function"
    return name + (" with the time of the price" if timed else "")


def _coverage(sources: Mapping[str, Any]) -> str:
    """The pairs the bot compares and the ones it does not, as the start line shows them."""
    names = [r["pair"] for r in PAIRS]
    off = [] if ANY_PAIR in sources else [n for n in names if n not in sources]
    return (f"covered: {', '.join(n for n in names if n not in off)}; "
            f"NOT COVERED: {', '.join(off) + ' (no firm price is set), ' if off else ''}"
            "any other pair and each trade price")


def _writer(log: Any) -> Callable[[str], Any]:
    if log is None:
        return lambda line: print(line, flush=True)
    if isinstance(log, logging.Logger):
        return log.info
    if callable(log):
        return log
    raise ConfigError("log is a function that takes one line, or a logging.Logger.")


def _error_text(e: BaseException) -> str:
    code = getattr(e, "code", None)
    return f"{code}: {clean(e, 160)}" if isinstance(code, str) else f"{type(e).__name__}: {clean(e, 160)}"


class _Bot:
    def __init__(self, guardian: Guardian, sources: dict[str, Any], tolerance: Decimal, dry_run: bool,
                 write: Callable[[str], Any]) -> None:
        self.g = guardian
        self.sources = sources
        self.timed = {name: _takes_time(src) for name, src in sources.items()}
        self.tol = tolerance
        self.dry_run = dry_run
        self.write = write
        self.done: set[tuple[str, int, str]] = set()  # proposals with a final decision
        self.kept: set[tuple[str, int, str]] = set()  # proposals with a KEEP line
        self.missed: dict[tuple[str, int, str], str] = {}  # the last NO-PRICE text of each proposal

    def line(self, action: str, text: str) -> str:
        out = f"{_new_york(int(self.g._clock()))} ET {action} {text}"
        self.write(out)
        return out

    def run_pass(self) -> list[Decision]:
        out = []
        for p in self.g.proposals():
            k = (p.feed_id, p.expiry, p.tx)
            if k not in self.done:
                out.append(self._decide(p, k))
        return out

    def _decision(self, action: str, p: Proposal, firm: Decimal | None = None, gap: Decimal | None = None,
                  **kw: Any) -> Decision:
        return Decision(action=action, pair=p.pair, kind=p.kind, price=p.price, firm=firm, gap_bp=gap,
                        tolerance_bp=self.tol, proposal=p, **kw)

    def _final(self, k: tuple[str, int, str], action: str, word: str, text: str, p: Proposal, **kw: Any) -> Decision:
        self.done.add(k)
        return self._decision(action, p, line=self.line(word, text), **kw)

    def _decide(self, p: Proposal, k: tuple[str, int, str]) -> Decision:
        none = "no pair" if p.kind in ("trade_price", "unknown") else "unlisted pair"
        label = f"{p.pair or none} {p.kind}: CRX {p.price}"
        tail = f"Proposal {p.tx}."
        try:
            check_cancellable(p.expiry)
        except BadRequest:
            return self._final(k, "report", "REPORT",
                               f"{label}; the kind is outside the guardian role; no action. {tail}", p)
        if p.pair is None:
            what = ("a trade price" if p.kind == "trade_price"
                    else f"feed {p.feed_id}, which is not a pair of this SDK version")
            return self._final(k, "report", "REPORT",
                               f"{label}; NOT COVERED: {what}. The bot does not compare it and does not cancel it. "
                               f"{tail}", p)
        if p.ready:
            return self._final(k, "late", "LATE",
                               f"{label}; the wait is over; the bot sends no cancel after it. {tail}", p)
        name = p.pair if p.pair in self.sources else ANY_PAIR
        if name not in self.sources:
            return self._final(k, "skip", "SKIP",
                               f"{label}; NOT COVERED: no firm price is set for {p.pair}. The bot does not compare it "
                               f"and does not cancel it. {tail}", p)
        try:
            firm = self._firm(name, p)
        except _NoPrice as e:
            why = str(e)
            line = ""
            if self.missed.get(k) != why:
                self.missed[k] = why
                line = self.line("NO-PRICE", f"{label}; no firm price ({why}); the next pass tries again. {tail}")
            return self._decision("no_price", p, line=line)
        self.missed.pop(k, None)
        exact = abs(p.price - firm) / firm * 10_000
        gap = exact.quantize(Decimal("0.1"))
        tol = _text(self.tol)
        facts = f"{label}, firm {_text(firm)}, gap {gap} bp"
        if exact <= self.tol:
            line = ""
            if k not in self.kept:
                self.kept.add(k)
                line = self.line("KEEP", f"{facts} <= {tol} bp. {tail}")
            return self._decision("keep", p, firm, gap, line=line)
        if self.dry_run:
            return self._final(k, "dry_run", "DRY-RUN", f"{facts} > {tol} bp. Would cancel; nothing sent. {tail}", p,
                               firm=firm, gap=gap)
        reason = f"{p.pair} {p.kind} {p.price} is {gap} bp off the firm price {_short(firm)}; tolerance {_short(self.tol)} bp"
        try:
            c = self.g.cancel(p, reason)
        except (NotGuardian, BadRequest) as e:
            if isinstance(e, BadRequest) and e.code != "not_cancellable":
                return self._failed(p, facts, tol, tail, firm, gap, e)
            return self._final(k, "report", "REPORT",
                               f"{facts} > {tol} bp; the guardian role does not cover this cancel "
                               f"({_error_text(e)}); no action. {tail}", p, firm=firm, gap=gap)
        except (CrxError, RpcError, requests.RequestException) as e:
            return self._failed(p, facts, tol, tail, firm, gap, e)
        recorded = ("reason recorded" if c.reason_recorded
                    else f"reason not recorded ({c.reason_error}); the cancel stands")
        return self._final(k, "cancel", "CANCEL", f"{facts} > {tol} bp. Cancel {c.tx}, {recorded}. {tail}", p,
                           firm=firm, gap=gap, cancel_tx=c.tx, reason_recorded=c.reason_recorded)

    def _failed(self, p: Proposal, facts: str, tol: str, tail: str, firm: Decimal, gap: Decimal,
                e: BaseException) -> Decision:
        line = self.line("FAILED", f"{facts} > {tol} bp; the cancel failed ({_error_text(e)}); the next pass tries "
                                   f"again while the wait lasts. {tail}")
        return self._decision("failed", p, firm, gap, line=line)

    def _firm(self, name: str, p: Proposal) -> Decimal:
        src, timed = self.sources[name], self.timed[name]
        if isinstance(src, Decimal):
            return src
        when = p.price_time if timed else None
        if timed and when is None:
            raise _NoPrice("the time of the CRX price cannot be read")
        if isinstance(src, str):
            return self._from_url(src.replace("{time}", str(when)), p.pair)
        try:
            value = src(p.pair, when) if timed else src(p.pair)
        except Exception as e:  # noqa: BLE001 - the owner's function; the next pass calls it again
            raise _NoPrice(f"the price function raised {type(e).__name__}: {clean(e, 80)}") from None
        if value is None:
            raise _NoPrice("the price function returned None")
        n = _number(value)
        if n is None:
            raise _NoPrice("the price function returned no number above 0")
        return n

    def _from_url(self, template: str, pair: str) -> Decimal:
        url = template.replace("{pair}", pair)
        host = urlsplit(url).hostname or "?"
        try:
            r = self.g._session.get(url, timeout=FETCH_TIMEOUT_S, allow_redirects=False)
        except requests.RequestException:
            raise _NoPrice(f"{host} did not answer") from None
        if r.status_code != 200:
            raise _NoPrice(f"{host} answered HTTP {r.status_code}")
        try:
            body = r.json()
        except ValueError:
            body = r.text
        if isinstance(body, Mapping):
            body = body.get("price", body.get(pair))
        n = _number(body)
        if n is None:
            raise _NoPrice(f"{host} sent no number above 0")
        return n


def guard(
    price: Any,
    tolerance_bp: Any,
    *,
    pair: str | None = None,
    key: str | bytes | None = None,
    key_file: Any = None,
    account: Any = None,
    live: bool = False,
    dry_run: bool = False,
    every: float = 15,
    once: bool = False,
    rpc_url: str | None = None,
    portal_url: str | None = None,
    log: Any = None,
) -> list[Decision]:
    """Run a price guardian: cancel each waiting manual price more than ``tolerance_bp`` from the owner's price.

    Args:
        price: The owner's price. A number, with ``pair=``. A mapping of pair to number, URL or function; the key
            ``"*"`` serves each pair the mapping does not name. An https URL: ``{pair}`` in it becomes the pair, such
            as ``USD/BRL``; the answer is a plain number, a JSON number, or JSON with ``price`` or the pair as a key.
            ``{time}`` in it becomes the time of the CRX price in Unix seconds (``Proposal.price_time``).
            A function that takes the pair, or the pair and that time (the second argument with no default), and
            returns a number, or None when it has no price. Return your own 5-minute average up to that time.
        tolerance_bp: The largest gap kept, in basis points: above 0, at most 10,000.
        pair: The one pair of ``price``. Without it, a URL or a function serves each pair of this SDK version. The
            start line names the pairs that are covered and the ones that are not.
        key, key_file, account: The guardian wallet, as for ``Guardian``. Not needed with ``dry_run=True``.
        live: False (default) for the Test venue; True for Live.
        dry_run: True logs each price the bot would cancel and sends nothing.
        every: Seconds between passes, 1 or more.
        once: True runs one pass and returns its decisions. Else the bot runs until stopped.
        rpc_url, portal_url: As for ``Guardian``.
        log: A function that takes each log line, or a ``logging.Logger`` (INFO). Default: print.

    Returns:
        With ``once=True``, one ``Decision`` per waiting price.

    Raises:
        ConfigError: An argument is wrong, or the key is missing. Nothing was sent.
        CrxError: With ``once=True``, the read of the waiting prices failed. Without it, the next pass tries again.
    """
    try:
        sources = _sources(price, pair)
        tolerance = _number(tolerance_bp)
        if tolerance is None or tolerance > MAX_TOLERANCE_BP:
            raise ConfigError(f"tolerance_bp is a number above 0 and at most {MAX_TOLERANCE_BP:,}.")
        for name, value in (("live", live), ("dry_run", dry_run), ("once", once)):
            if not isinstance(value, bool):
                raise ConfigError(f"{name} must be True or False.")
        if isinstance(every, bool) or not isinstance(every, (int, float)) or not every >= 1:
            raise ConfigError("every is 1 second or more.")
        write = _writer(log)
        g = Guardian(key, key_file=key_file, account=account, test=not live, rpc_url=rpc_url, portal_url=portal_url)
    finally:
        key = None
    if g.address is None and not dry_run:
        raise ConfigError("crx.guard needs the guardian key: key=, key_file= or account=. "
                          "dry_run=True runs without one.")
    bot = _Bot(g, sources, tolerance, dry_run, write)
    prices = ", ".join(f"{'every pair' if n == ANY_PAIR else n} {_shown(s, bot.timed[n])}" for n, s in sources.items())
    bot.line("START", f"guardian {g.address or 'with no key'} on the {'Live' if live else 'Test venue'}; "
                      f"tolerance {_text(tolerance)} bp; firm prices: {prices}; {_coverage(sources)}; "
                      f"{'one pass' if once else f'a pass every {every:g} s'}"
                      f"{'; dry run, nothing is sent' if dry_run else ''}.")
    while True:
        try:
            decisions = bot.run_pass()
        except ConfigError:
            raise
        except (CrxError, RpcError, requests.RequestException) as e:
            if once:
                raise
            bot.line("ERROR", f"the read of the waiting prices failed ({_error_text(e)}); the next pass tries again.")
            decisions = []
        if once:
            return decisions
        g._sleep(float(every))


def _cli_prices(items: list[str]) -> dict[str, str]:
    """``--price`` items as a mapping of prices: ``PAIR=PRICE``, or one https URL for every pair."""
    out: dict[str, str] = {}
    for item in items:
        if _is_url(item):
            name, value = ANY_PAIR, item.strip()
        else:
            left, sep, value = item.partition("=")
            if not sep:
                raise ConfigError(f"--price {clean(item, 40)!r} is not PAIR=PRICE, such as USD/BRL=5.98, "
                                  "or an https URL.")
            name = _pair_name(left)
        if name in out:
            raise ConfigError(f"--price names {'a URL for every pair' if name == ANY_PAIR else name} twice.")
        out[name] = value.strip()
    return out


def main(argv: list[str] | None = None) -> int:
    """Run ``crx-guardian``. Return 0 when done, 1 when a pass failed (``--once``: a cancel failed or a firm price
    was missing), 2 on a setup error. A usage error exits 2 through argparse."""
    parser = argparse.ArgumentParser(
        prog="crx-guardian",
        description="Cancel each waiting manual price more than --tolerance-bp from the firm price. "
                    "Test venue unless --live.")
    parser.add_argument("--price", action="append", required=True, metavar="PAIR=PRICE",
                        help="firm price: USD/BRL=5.98, USD/MXN=https://... ({pair} and {time} allowed), or one "
                             "https URL for every pair; repeat for each pair")
    parser.add_argument("--tolerance-bp", required=True, metavar="BP", help="largest gap kept, in basis points")
    parser.add_argument("--key-file", metavar="PATH", help="guardian key file, owner-only (not needed with --dry-run)")
    parser.add_argument("--live", action="store_true", help="run on Live (default: Test venue)")
    parser.add_argument("--dry-run", action="store_true", help="log each cancel the bot would send; send nothing")
    parser.add_argument("--once", action="store_true", help="run one pass and stop")
    parser.add_argument("--every", type=float, default=15, metavar="SECONDS", help="seconds between passes (15)")
    parser.add_argument("--rpc-url", metavar="URL", help="chain RPC (Live: required, or CRX_RPC)")
    parser.add_argument("--portal-url", metavar="URL", help="guardian portal for the reasons")
    a = parser.parse_args(argv)
    try:
        if not a.key_file and not a.dry_run:
            raise ConfigError("--key-file is needed; --dry-run runs without one.")
        decisions = guard(_cli_prices(a.price), a.tolerance_bp, key_file=a.key_file, live=a.live,
                          dry_run=a.dry_run, every=a.every, once=a.once, rpc_url=a.rpc_url, portal_url=a.portal_url)
    except ConfigError as e:
        print(f"crx-guardian: {e}", file=sys.stderr)
        return 2
    except (CrxError, RpcError, requests.RequestException) as e:
        print(f"crx-guardian: {_error_text(e)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 1 if any(d.action in ("failed", "no_price") for d in decisions) else 0


if __name__ == "__main__":
    sys.exit(main())
