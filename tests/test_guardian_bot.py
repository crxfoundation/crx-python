"""crx.guard: the one-line price guardian, on the scripted chain and portal of test_guardian."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from functools import partial

import pytest
from eth_utils import keccak

import crx
from crx import guardian as gd
from crx import guardian_bot as gb

from .conftest import Resp
from .test_guardian import BRL, E1, HEAD, MXN, NOW, PORTAL, ROLES, TERMS, key, make, node, session  # noqa: F401

PROPOSER = "0x" + "5e" * 20


class Stop(Exception):
    """Ends a guard loop after the planned passes."""


@pytest.fixture
def built(monkeypatch, make, node, session, key):
    """Route guard()'s Guardian to the scripted node. ``built.passes`` caps the passes of a loop."""

    class Built(list):
        passes = 1

    seen = Built()

    def factory(key_=None, *, key_file=None, account=None, test=False, rpc_url=None, portal_url=None):
        g = make(test=test, with_key=key_ is not None)
        done = []

        def sleep(_s):
            done.append(_s)
            if len(done) >= seen.passes:
                raise Stop

        g._sleep = sleep
        seen.append(g)
        return g

    monkeypatch.setattr(gb, "Guardian", factory)
    node.members.add(key.address.lower())
    session.routes[("POST", "/api/v1/reasons")] = (200, {"recorded": True})
    return seen


def run(price, tolerance=50, **kw):
    lines = []
    out = gb.guard(price, tolerance, key=kw.pop("key", "k"), log=lines.append, **kw)
    return out, lines


@pytest.mark.parametrize("firm", ["5.98", "5.980000000" + "0" * 300 + "1"])  # a long firm price keeps the reason short
def test_a_price_outside_the_tolerance_is_cancelled_at_once_with_both_prices_in_the_reason(built, node, session, firm):
    tx = node.propose(BRL["feedId"], E1, 6_160_000, NOW + 3600, block=100)
    (d,), lines = run(firm, pair="USD/BRL", once=True)
    assert [s["to"] for s in node.sent] == [ROLES] and (BRL["feedId"], E1) not in node.pending
    reason = session.posts[-1]["body"]["reason"]
    assert reason == "USD/BRL fixing 6.160000 is 301.0 bp off the firm price 5.98; tolerance 50 bp"
    if firm != "5.98":
        return
    assert (d.action, d.firm, d.gap_bp, d.reason_recorded) == ("cancel", Decimal("5.98"), Decimal("301.0"), True)
    assert lines[-1] == d.line and lines[-1].split(" ET ")[1] == (
        f"CANCEL USD/BRL fixing: CRX 6.160000, firm 5.98, gap 301.0 bp > 50 bp. Cancel {d.cancel_tx}, "
        f"reason recorded. Proposal {tx}.")


def test_a_price_inside_the_tolerance_is_kept_logged_once_and_cancelled_once_the_firm_price_moves(built, node):
    node.propose(MXN["feedId"], E1, 18_018_000, NOW + 3600, block=100)
    firm = iter([18.0, 18.0, 17.0])
    built.passes = 3
    lines = []
    with pytest.raises(Stop):
        gb.guard(lambda pair: next(firm), 50, key="k", log=lines.append)
    words = [line.split(" ET ")[1].split()[0] for line in lines]
    assert words == ["START", "KEEP", "CANCEL"]
    assert "gap 10.0 bp <= 50 bp" in lines[1] and len(node.sent) == 1


def test_a_dry_run_logs_the_cancel_it_would_send_and_sends_nothing_with_no_key(built, node, session):
    node.propose(BRL["feedId"], E1, 6_160_000, NOW + 3600, block=100)
    (d,), lines = run({"USD/BRL": "5.98"}, key=None, dry_run=True, once=True)
    assert node.sent == [] and session.posts == [] and built[0].address is None
    assert d.action == "dry_run" and "Would cancel; nothing sent." in d.line
    assert "dry run, nothing is sent" in lines[0]


@pytest.mark.parametrize("price, pair, route", [
    (5.98, "USD/BRL", None),
    ("5.98", "usd/brl", None),
    ({"USD/BRL": Decimal("5.98")}, None, None),
    (lambda pair: {"USD/BRL": 5.98}[pair], None, None),
    (PORTAL + "/px/{pair}", None, ("/px/USD/BRL", (200, "5.98\n"))),
    (PORTAL + "/px", "USD/BRL", ("/px", (200, 5.98))),
    ({"*": PORTAL + "/px"}, None, ("/px", (200, {"price": "5.98"}))),
    (PORTAL + "/all", None, ("/all", (200, {"USD/BRL": 5.98, "USD/MXN": 18.0}))),
])
def test_each_firm_price_source_gives_the_same_firm_price(built, node, session, price, pair, route):
    node.propose(BRL["feedId"], E1, 6_160_000, NOW + 3600, block=100)
    if route:
        session.routes[("GET", route[0])] = route[1]
    (d,), _ = run(price, pair=pair, dry_run=True, once=True)
    assert (d.action, d.firm) == ("dry_run", Decimal("5.98"))


def _unreadable(calls):
    def fn(*args):
        calls.append(args)
        return 5.98
    fn.__signature__ = "none"  # inspect.signature raises
    return fn


PROPOSED = NOW + 3600 - gd.DELAY_S
FIXING, FINAL, MARK = (BRL["feedId"], E1), (BRL["pairId"], gd.FINAL_FIX_MARK), (BRL["feedId"], gd.MARK_SLOT_A)


@pytest.mark.parametrize("make_price, slot, asked", [
    (lambda c: lambda pair: c.append((pair,)) or 5.98, FIXING, ("USD/BRL",)),
    (lambda c: lambda pair, cache=None: c.append((pair, cache)) or 5.98, FIXING, ("USD/BRL", None)),
    (lambda c: lambda *a: c.append(a) or 5.98, FIXING, ("USD/BRL",)),
    (_unreadable, FIXING, ("USD/BRL",)),
    (lambda c: lambda pair, when: c.append((pair, when)) or 5.98, FIXING, ("USD/BRL", E1)),
    (lambda c: lambda pair, when: c.append((pair, when)) or 5.98, FINAL, ("USD/BRL", PROPOSED)),
    (lambda c: lambda pair, when: c.append((pair, when)) or 5.98, MARK, ("USD/BRL", PROPOSED)),
    (lambda c: partial(lambda n, pair, when: c.append((n, pair, when)) or 5.98, 5), FIXING, (5, "USD/BRL", E1)),
    (PORTAL + "/px/{pair}", FIXING, "/px/USD/BRL"),
    (PORTAL + "/px/{pair}?at={time}", FIXING, f"/px/USD/BRL?at={E1}"),
])
def test_a_price_source_that_asks_for_the_time_gets_the_time_of_the_price(built, node, session, make_price, slot, asked):
    node.propose(*slot, 6_160_000, NOW + 3600, block=100)
    calls = []
    url = isinstance(make_price, str)
    if url:
        session.routes[("GET", asked)] = (200, 5.98)
    (d,), lines = run(make_price if url else make_price(calls), dry_run=True, once=True)
    assert (d.action, d.firm) == ("dry_run", Decimal("5.98"))
    assert PORTAL + asked in session.gets if url else calls == [asked]
    timed = "{time}" in make_price if url else asked[-1] in (E1, PROPOSED)
    assert ("with the time of the price" in lines[0]) is timed
    trade = replace(d.proposal, kind="trade_price", expiry=gd.TRADE_PRICE_TAG | E1, pair=None)
    assert trade.price_time == E1


@pytest.mark.parametrize("firm, feed, covered, line", [
    (lambda pair: 1.05, "0x" + "ab" * 32, "NOT COVERED: any other pair and each trade price",
     "REPORT unlisted pair fixing: CRX 6.160000; NOT COVERED: feed 0x" + "ab" * 32),
    ({"USD/BRL": 5.98}, gd.PAIRS[3]["feedId"],
     "covered: USD/BRL; NOT COVERED: USD/MXN, USDC/USDT, EUR/USD, USD/INR, USD/PHP, BTC/USD (no firm price is set)",
     "SKIP EUR/USD fixing: CRX 6.160000; NOT COVERED: no firm price is set for EUR/USD"),
])
def test_a_pair_the_bot_does_not_cover_is_named_at_start_and_on_a_waiting_price(built, node, firm, feed, covered, line):
    node.propose(feed, E1, 6_160_000, NOW + 3600, block=100)
    _, lines = run(firm, once=True)
    assert covered in lines[0] and line in lines[1] and "does not cancel it" in lines[1]
    assert len(lines) == 2 and node.sent == []


@pytest.mark.parametrize("row", gd.PAIRS, ids=lambda r: r["pair"])
def test_each_listed_pair_is_compared_and_cancelled_by_its_feed_and_by_its_pair_id(built, node, row):
    assert row["pairId"] == "0x" + keccak(text=row["code"]).hex()
    node.propose(row["feedId"], E1, 6_160_000, NOW + 3600, block=100)
    node.propose(row["pairId"], gd.FINAL_FIX_MARK, 6_160_000, NOW + 3600, block=101)
    out, _ = run(5.98, pair=row["pair"], once=True)
    assert [(d.pair, d.action) for d in out] == [(row["pair"], "cancel")] * 2 and node.pending == {}


@pytest.mark.parametrize("case", ["trade price", "trade hold", "no role"])
def test_a_price_outside_the_guardian_role_is_reported_and_nothing_is_sent(built, node, key, case):
    if case == "trade price":
        node.propose(TERMS, gd.TRADE_PRICE_TAG | E1, 6_160_000, NOW + 3600, block=100)
    elif case == "trade hold":
        node.propose(BRL["feedId"], gd.TRADE_HOLD_TAG | E1, 6_160_000, NOW + 3600, block=100)
    else:
        node.members.clear()
        node.propose(BRL["feedId"], E1, 6_160_000, NOW + 3600, block=100)
    (d,), lines = run(lambda pair: 5.98, once=True)
    assert d.action == "report" and node.sent == []
    assert " ET REPORT " in lines[-1] and lines[-1].endswith(f"Proposal {d.proposal.tx}.")


def test_the_test_venue_is_the_default_and_live_needs_live_true(built):
    run(5.98, pair="USD/BRL", once=True)
    with pytest.raises(crx.ConfigError):  # the scripted node serves the test chain, not Live
        run(5.98, pair="USD/BRL", once=True, live=True)
    assert [g.mode for g in built] == ["test", "live"]


def test_a_missing_firm_price_or_a_failed_cancel_sends_nothing_final_and_the_next_pass_tries_again(
        built, node, session, monkeypatch):
    node.propose(BRL["feedId"], E1, 6_160_000, NOW + 3600, block=100)
    answers = [(503, {}), (503, {})]
    portal_get = session.get
    session.get = lambda url, params=None, **kw: (
        Resp(*answers.pop(0)) if url.endswith("/px") and answers else portal_get(url, params=params, **kw))
    session.routes[("GET", "/px")] = (200, 5.98)
    built.passes = 4
    factory = gb.Guardian

    def flaky(*a, **kw):  # the first cancel fails
        g = factory(*a, **kw)
        real, tries = g.cancel, []

        def cancel(p, reason):
            tries.append(p)
            if len(tries) == 1:
                raise crx.TxFailed("cancel would revert: test")
            return real(p, reason)

        g.cancel = cancel
        return g

    monkeypatch.setattr(gb, "Guardian", flaky)
    lines = []
    with pytest.raises(Stop):
        gb.guard(PORTAL + "/px", 50, key="k", log=lines.append)
    words = [line.split(" ET ")[1].split()[0] for line in lines]
    assert words == ["START", "NO-PRICE", "FAILED", "CANCEL"]  # the second 503 repeats the first: no new line
    assert "safe.test answered HTTP 503" in lines[1] and "/px" not in lines[1]
    assert len(node.sent) == 1


@pytest.mark.parametrize("argv, code, out", [
    (["--price", "USD/BRL=5.98", "--tolerance-bp", "50", "--dry-run", "--once"], 0, "DRY-RUN USD/BRL"),
    (["--price", "USD/BRL=" + PORTAL + "/down", "--tolerance-bp", "50", "--dry-run", "--once"], 1, "NO-PRICE"),
    (["--price", "USD/BRL=5.98", "--tolerance-bp", "50", "--once"], 2, "--key-file is needed"),
    (["--price", "5.98", "--tolerance-bp", "50", "--dry-run"], 2, "is not PAIR=PRICE"),
    (["--price", "GBP/USD=1.3", "--tolerance-bp", "50", "--dry-run"], 2, "Unknown pair 'GBP/USD'"),
    (["--price", "USD/BRL=http://px.example", "--tolerance-bp", "50", "--dry-run"], 2, "must be https"),
    (["--price", "USD/BRL=5.98", "--tolerance-bp", "0", "--dry-run"], 2, "tolerance_bp"),
    (["--price", "USD/BRL=5.98", "--tolerance-bp", "50", "--dry-run", "--every", "0"], 2, "every is 1 second"),
    (["--tolerance-bp", "50"], 2, "--price"),
])
def test_the_cli_parses_its_flags_and_exits_with_one_line_on_an_error(built, node, capsys, argv, code, out):
    node.propose(BRL["feedId"], E1, 6_160_000, NOW + 3600, block=100)
    try:
        got = gb.main(argv)
    except SystemExit as e:  # argparse
        got = e.code
    std = capsys.readouterr()
    assert got == code
    if code == 0 or code == 1 and out == "NO-PRICE":
        assert out in std.out and std.err == ""
    else:
        assert out in std.err and "Traceback" not in std.err
        assert len([ln for ln in std.err.splitlines() if ln.startswith("crx-guardian")]) == 1
