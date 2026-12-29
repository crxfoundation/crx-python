"""A POST that answers 503 service_restarting goes again for up to 6 s, with the same body and new auth headers.
Once it went again, any answer but a 2xx reads as that 503: the gateway can hold the first send."""

import json
import time

import pytest
import requests
from eth_account import Account
from eth_account.messages import encode_defunct

import crx
from crx import _close
from crx import _takeover as tko
from crx._chain import Rpc
from crx._http import Gateway, rest_message

from . import test_takeover as tk
from .conftest import WEEK, Clock, Pauses, other_rfq
from .test_money import Chain, balance_body, gate, item_row
from .test_quote_trade import QID, RFQ, TXH, accepts, clock, venue  # noqa: F401 (fixtures)
from .test_transport import http, js, server  # noqa: F401 (fixtures)

LINE = "The service is restarting. Retry in a few seconds."
PATH = f"/rfqs/{RFQ}/accept"
BODY = {"quote_id": QID, "sig": "0x" + "ab" * 65}
TAKEN = {"rfq_id": RFQ, "quote_id": QID, "client_quote_id": None}
TOKEN = "cd" * 32


def restarting_body(secs=1, **more):
    """The gateway's 503 service_restarting body: ``details`` holds ``more`` and ``retry_after_secs`` unless
    ``secs`` is None."""
    body = {"error": LINE, "code": "service_restarting", "outcome": "unavailable", "message": LINE}
    details = {**({} if secs is None else {"retry_after_secs": secs}), **more}
    return {**body, "details": details} if details else body


def restarting(secs=1, **more):
    """The 503 service_restarting answer, with ``Retry-After: secs`` unless ``secs`` is None."""
    return (503, "application/json", js(restarting_body(secs, **more)),
            {} if secs is None else {"Retry-After": str(secs)})


def refused(status, code):
    return status, "application/json", js({"error": code, "code": code})


OK = (200, "application/json", js(TAKEN))

STILL = ("server_error", "service_restarting")

ROWS = [  # name, the POST's answers in order, posts, pauses, the outcome: the 200 body, or (code, gateway code)
    ("restarting, then 200", [restarting(), OK], 2, [1], TAKEN),
    ("restarting for 4 s, then 200", [restarting()] * 4 + [OK], 5, [1] * 4, TAKEN),
    ("restarting past the 6 s cap", [restarting()], 7, [1] * 6, STILL),
    ("Retry-After 30 is past the cap", [restarting(30), OK], 1, [], STILL),
    ("Retry-After 0 waits 0.5 s", [restarting(0), OK], 2, [0.5], TAKEN),
    ("no Retry-After waits 1 s", [restarting(None), OK], 2, [1], TAKEN),
    ("500", [refused(500, "internal"), OK], 1, [], ("server_error", "internal")),
    ("409", [refused(409, "conflict"), OK], 1, [], ("conflict", "conflict")),
    ("503 service_unavailable", [refused(503, "service_unavailable"), OK], 1, [],
     ("service_unavailable", "service_unavailable")),
    # A resend's refusal reads as the 503 before it. A 401: a seat clock behind the gateway's past its restart.
    ("restarting, then 409", [restarting(), refused(409, "round_closed"), OK], 2, [1], STILL),
    ("restarting, then 429", [restarting(), refused(429, "rate_limited"), OK], 2, [1], STILL),
    ("restarting, then 503 service_unavailable", [restarting(), refused(503, "service_unavailable"), OK], 2, [1],
     STILL),
    ("restarting, then 401", [restarting(), refused(401, "unauthorized"), OK], 2, [1], STILL),
    ("restarting, then no answer", [restarting(), (None, "", b""), OK], 2, [1], STILL),
]

DROP = object()  # the resend gets no answer
HELD_THEN = {  # the gateway holds the first send, answers it 503 service_restarting, then answers the resend so
    "409 round_closed": (409, {"code": "round_closed", "error": "the round was released before its trade opened"}),
    "429 rate_limited": (429, {"code": "rate_limited", "error": "a burst on the seat budget",
                               "details": {"retry_after_secs": 5}}, {"Retry-After": "5"}),
    "503 service_unavailable": (503, {"code": "service_unavailable", "error": "access cannot be checked now"}),
    "no answer": DROP,
}
RESENDS = [HELD_THEN["409 round_closed"], (410, {"code": "quote_expired", "error": "expired"}),
           (409, {"code": "trade_stale", "details": {"trade_template": "?"}}),
           (503, restarting_body(), {"Retry-After": "1"})]
UNDECIDED = [  # the RFQ view, seconds past the quote end, the RFQ's events on GET /trades, the trade's status then
    ({"status": "expired"}, 121, ["trade.refused"], "refused"),
    ({"status": "expired"}, 121, ["rfq.expired"], "refused"),
    ({"status": "expired"}, 121, ["trade.opened"], "open"),
    ({"status": "expired"}, 121, ["trade.opened", "trade.final"], "open"),
    ({"status": "expired"}, 121, ["trade.opened", "trade.retracted"], "pending"),
    ({"status": "expired"}, -1, ["rfq.expired"], "refused"),
    ({"status": "expired"}, 121, ["trade.opened", "trade.refused"], "refused"),
    ({"status": "open"}, 121, ["trade.refused"], "refused"),
    ({"status": "signing", "trade_status": "pending"}, 121, ["trade.refused"], "pending"),
    ({"status": "cancelled"}, 120, ["rfq.cancelled"], "refused"),
    ({"status": "cancelled"}, 119, ["rfq.cancelled"], "pending"),
    ({"status": "cancelled"}, 121, ["trade.opened", "trade.retracted", "rfq.cancelled"], "pending"),
    ((429, {"code": "rate_limited", "error": "busy"}), 121, ["trade.opened", "trade.refused"], "refused"),
    ((429, {"code": "rate_limited", "error": "busy"}), 121, ["rfq.cancelled"], "pending"),
    ({"status": "cancelled", "kind": "close"}, 121, ["rfq.cancelled"], "pending"),
    ({"status": "cancelled"}, 121, ["rfq.cancelled", "trade.opened"], "open"),
    ({"status": "cancelled"}, 121, ["trade.opened", "rfq.cancelled"], "open"),
    ({"status": "expired"}, 121, ["trade.opened", "trade.retracted", "rfq.expired"], "refused"),
    ({"status": "expired"}, -1, ["rfq.expired"], "open", "an open position"),
    ({"status": "signing", "trade_status": "sending"}, 121, ["trade.refused"], "sending", "an open position"),
]
LOOPED = "0x" + "e1" * 32  # a close round whose posts always answer 503 service_restarting


def held_position():
    """A ``/positions`` row of the RFQ's trade: open, not final."""
    return {"trade_id": "0x" + "20" * 32, "rfq_id": RFQ, "pair": "USD/MXN", "side": 1, "notional": "25000",
            "rate": "18.5", "settlement": 1_790_000_000_000, "status": "open", "final": False}


def outcome(call):
    try:
        return call()
    except Exception as e:  # noqa: BLE001 - the row names the error
        return getattr(e, "code", type(e).__name__), getattr(e, "gateway_code", None)


def held_then(first, second):
    """Return a route: the first post goes to ``first`` and answers 503 service_restarting; a resend answers
    ``second``."""
    posts = []

    def route(req):
        posts.append(req["body"])
        if len(posts) == 1:
            first(req)
            return 503, restarting_body(), {"Retry-After": "1"}
        if second is DROP:
            raise requests.ConnectionError("connection reset by peer")
        return second
    return route, posts


def test_a_post_that_answers_503_service_restarting_goes_again_and_a_refused_resend_reads_as_that_503(
        server, http, account, make_client, venue, session, clock, health):
    me = account.address.lower()
    raw = json.dumps(BODY, separators=(",", ":")).encode()
    for name, answers, posts, pauses, out in ROWS:
        server.seen.clear()
        server.answers[("POST", PATH)] = list(answers)
        gw = Gateway(server.url, account, http)
        gw.sleep = slept = Pauses()
        assert outcome(lambda: gw.request("POST", PATH, body=BODY)) == out, name
        sent = [(h, b) for m, p, h, b in server.seen if (m, p) == ("POST", PATH)]
        assert (len(sent), slept) == (posts, pauses), name
        assert {b for _, b in sent} == {raw}, name
        stamps = [int(h["x-crx-ts"]) for h, _ in sent]
        assert stamps == sorted(set(stamps)), name  # the resend signs a new stamp
        for h, b in sent:
            msg = rest_message("POST", PATH, me, me, int(h["x-crx-ts"]), b)
            assert Account.recover_message(encode_defunct(text=msg), signature=h["x-crx-sig"]).lower() == me, name

    # Send time counts toward the cap: each send here takes 2 s on the cap's clock.
    server.seen.clear()
    server.answers[("POST", PATH)] = [restarting()]
    gw = Gateway(server.url, account, http)
    gw.sleep = slept = Pauses()
    gw._mono = lambda: 2 * len(server.seen) + sum(slept)
    assert outcome(lambda: gw.request("POST", PATH, body=BODY)) == STILL
    assert (len(server.seen), slept) == (3, [1, 1])

    # The answer keeps each 503's details: a later value wins, and an earlier member stays.
    server.seen.clear()
    server.answers[("POST", PATH)] = [restarting(1, rfq_id=RFQ), restarting(2), refused(409, "own_round_open")]
    gw = Gateway(server.url, account, http)
    gw.sleep = slept = Pauses()
    try:
        gw.request("POST", PATH, body=BODY)
    except crx.ServerError as e:
        kept = (e.gateway_code, e.details.get("rfq_id"), e.details.get("retry_after_secs"))
    assert (kept, len(server.seen), slept) == (("service_restarting", RFQ, 2), 3, [1, 2])

    # A session token refused on a turn past the cap: no new sign-in, no second send; the call reads as the 503.
    server.seen.clear()
    signed_in = (200, "application/json", js({"token": TOKEN, "ttl_ms": 3_600_000, "custody": me, "signer": me}))
    server.answers[("POST", "/session")] = signed_in
    server.answers[("POST", PATH)] = [restarting(), refused(401, "unauthorized"), OK]
    gw = Gateway(server.url, account, http, login=True)
    gw.sleep = slept = Pauses()
    gw._mono = lambda: 2.5 * len(server.seen) + sum(slept)
    assert outcome(lambda: gw.request("POST", PATH, body=BODY)) == STILL
    assert [p for _, p, _, _ in server.seen] == ["/session", PATH, PATH]

    # A GET keeps its one retry after 0.5 s.
    server.seen.clear()
    server.answers[("GET", "/balance")] = [restarting(), restarting(), OK]
    gw = Gateway(server.url, account, http)
    gw.sleep = slept = Pauses()
    assert outcome(lambda: gw.request("GET", "/balance")) == ("server_error", "service_restarting")
    assert ([m for m, _, _, _ in server.seen], slept) == (["GET", "GET"], [0.5])

    # The session mint goes again, signed anew; the session call sends its token again.
    server.seen.clear()
    mint = (200, "application/json", js({"token": TOKEN, "ttl_ms": 3_600_000, "custody": me, "signer": me}))
    server.answers[("POST", "/session")] = [restarting(), mint]
    server.answers[("POST", PATH)] = [restarting(), OK]
    gw = Gateway(server.url, account, http, login=True)
    gw.sleep = slept = Pauses()
    assert gw.request("POST", PATH, body=BODY) == TAKEN
    assert [(p, h.get("x-crx-session"), b) for _, p, h, b in server.seen] == [
        ("/session", None, b""), ("/session", None, b""), (PATH, TOKEN, raw), (PATH, TOKEN, raw)]
    mints = [int(h["x-crx-ts"]) for _, p, h, _ in server.seen if p == "/session"]
    assert mints[0] < mints[1] and slept == [1, 1]

    # A GET of a session client: its sign-in goes again.
    server.seen.clear()
    server.answers[("POST", "/session")] = [restarting(), mint]
    server.answers[("GET", "/balance")] = OK
    gw = Gateway(server.url, account, http, login=True)
    gw.sleep = slept = Pauses()
    assert gw.request("GET", "/balance") == TAKEN
    assert ([p for _, p, _, _ in server.seen], slept) == (["/session", "/session", "/balance"], [1])

    # On the /rpc route a read goes once more; a send goes once, and its hash tracks it.
    gw = Gateway(server.url, account, http)
    gw.sleep = Pauses()
    rpc = Rpc(server.url + "/rpc", http, gateway=gw)
    for method, params, posts, out in [("eth_blockNumber", [], 2, 1000),
                                       ("eth_sendRawTransaction", ["0x02"], 1, ("server_error", "service_restarting"))]:
        server.seen.clear()
        server.answers[("POST", "/rpc")] = [restarting(), (200, "application/json",
                                                           js({"jsonrpc": "2.0", "id": 1, "result": "0x3e8"}))]
        assert outcome(lambda: rpc.int(method, *params)) == out, method
        assert [p for _, p, _, _ in server.seen] == ["/rpc"] * posts, method

    # trade(): the signed accept meets the restart once; the resend opens one trade on the same signature.
    first = []

    def accept(req):
        if "sig" in req["body"] and not first:
            first.append(req)
            return 503, restarting_body(), {"Retry-After": "1"}
        return venue.accept(req)

    session.routes[("POST", PATH)] = accept
    c = make_client(clock=clock)
    slept = []
    c._sleep = lambda s: (slept.append(s), clock.sleep(s))
    t = c.trade(c.quote("USD/MXN", "buy", 25_000, settles=WEEK))
    assert (t.status, t.tx, t.quote_id) == ("open", TXH, QID)
    signed = [b for b in accepts(session) if "sig" in b]
    assert len(signed) == 2 and signed[0] == signed[1] and slept[0] == 1


    # The gateway holds the signed accept, then refuses the resend or gives no answer: the trade status decides.
    for name, second in HELD_THEN.items():
        venue.reset()
        venue.script = [("sending", None), ("open", TXH)]
        route, posts = held_then(venue.accept, second)
        session.routes[("POST", PATH)] = lambda req, route=route: route(req) if "sig" in req["body"] else venue.accept(req)
        c = make_client(clock=clock)
        q = c.quote("USD/MXN", "buy", 25_000, settles=WEEK)
        assert (outcome(lambda: c.trade(q).status), len(posts), posts[0] == posts[-1]) == ("open", 2, True), name

    # No answer to the resend and no RFQ status ends the trade: GET /trades, read to its last page, does.
    other = {"rfq_id": "0x" + "cd" * 32}
    session.routes[("GET", "/positions")] = {"positions": []}
    for n, (view, past, events, end, *held) in enumerate(UNDECIDED):
        venue.reset()
        route, posts = held_then(venue.accept, RESENDS[n % len(RESENDS)])
        session.routes[("POST", PATH)] = lambda req, route=route: (
            route(req) if "sig" in req["body"] else venue.accept(req))
        session.routes[("GET", f"/rfqs/{RFQ}")] = venue.view
        tape = []

        def trades(req, tape=tape):
            after = int(req["query"]["after"][0])
            return {"trades": tape[after:after + 1000], "seq": min(max(len(tape), after), after + 1000)}

        session.routes[("GET", "/trades")] = trades
        c = make_client(clock=clock)
        q = c.quote("USD/MXN", "buy", 25_000, settles=WEEK)
        session.routes[("GET", f"/rfqs/{RFQ}")] = {"status": "open"}
        assert c.trade(q, wait=0).status == "pending", n
        sent = len(posts)
        clock.t = q.rfq["quote_expiry_max"] + past
        session.routes[("GET", f"/rfqs/{RFQ}")] = view
        before = "sending" if end == "sending" else "pending"
        assert c.trade(q, wait=0).status == before, n
        with pytest.raises(crx.TradeUnknown, match="do not trade again; read GET /trades"):
            c.trade(other_rfq(q), wait=0)
        tape += [{"type": "rfq.expired", "data": other}] * 1000
        assert c.trade(q, wait=0).status == before, n
        if n in (2, 8):  # an open position before its event: provisional, also after rfq.expired or a served pending
            tape += [{"type": "rfq.expired", "data": {"rfq_id": RFQ}}] if n == 2 else []
            session.routes[("GET", "/positions")] = {"positions": [held_position()]}
            for _ in range(2):
                t = c.trade(q, wait=0)
                assert (t.status, t.provisional, t.final) == ("open", True, False), n
            session.routes[("GET", "/positions")] = {"positions": []}
        if held:
            session.routes[("GET", "/positions")] = {"positions": [held_position()]}
        tape += [{"type": kind, "data": {"rfq_id": RFQ, "provisional": kind == "trade.opened"}}
                 for kind in ["rfq.opened", *events]]
        t = c.trade(q, wait=0)
        assert (t.status, len(posts)) == (end, sent), (n, events)
        assert t.provisional == (end == "open" and "trade.final" not in events), (n, events)
        assert t.final == ("trade.final" in events), (n, events)
        if held:
            session.routes[("GET", "/positions")] = {"positions": []}
        if held or end != "open" or t.final:
            continue
        # An open trade that is not final is read again: the tape takes it back, a position or the tape opens it.
        for kind, rows, then in [(None, [], ("open", True, False)), ("trade.retracted", [], ("pending", False, False)),
                                 (None, [held_position()], ("pending", False, False)),
                                 ("trade.opened", [held_position()], ("open", True, False)),
                                 ("trade.final", [], ("open", False, True))]:
            tape += [{"type": kind, "data": {"rfq_id": RFQ, "provisional": True}}] if kind else []
            session.routes[("GET", "/positions")] = {"positions": rows}
            t = c.trade(q, wait=0)
            assert ((t.status, t.provisional, t.final), len(posts)) == (then, sent), (n, kind)

    # A restored tape refuses the cursor. The read from 0 fails, refuses the cursor again or does not advance:
    # the trade stays pending, and the next read loses no event.
    venue.reset()
    route, posts = held_then(venue.accept, RESENDS[0])
    session.routes[("POST", PATH)] = lambda req: route(req) if "sig" in req["body"] else venue.accept(req)
    session.routes[("GET", f"/rfqs/{RFQ}")] = venue.view
    c = make_client(clock=clock)
    q = c.quote("USD/MXN", "buy", 25_000, settles=WEEK)
    session.routes[("GET", f"/rfqs/{RFQ}")] = {"status": "open"}
    assert c.trade(q, wait=0).status == "pending"
    clock.t = q.rfq["quote_expiry_max"] + 121
    session.routes[("GET", f"/rfqs/{RFQ}")] = {"status": "expired"}
    past = (409, {"code": "conflict", "error": "past the tape", "details": {"field": "after"}})
    noise = {"type": "rfq.expired", "data": other}
    pages = [{"trades": [noise] * 3, "seq": 3},
             past, (429, {"code": "rate_limited", "error": "busy"}, {"Retry-After": "60"}),
             {"trades": [noise] * 1000, "seq": 1000}, past, {"trades": [noise] * 1000, "seq": 1000}, past,
             past, {"trades": [noise] * 1000, "seq": 0},
             {"trades": [{"type": "trade.opened", "data": {"rfq_id": RFQ}}], "seq": 5}]
    read = []

    def tape_page(req):
        read.append(int(req["query"]["after"][0]))
        return pages.pop(0)

    session.routes[("GET", "/trades")] = tape_page
    assert [c.trade(q, wait=0).status for _ in range(5)] == ["pending"] * 4 + ["open"]
    assert (read, pages) == ([0, 3, 0, 0, 1000, 0, 1000, 1000, 0, 0], [])

    # The gateway queues the signed withdraw, then refuses the resend or gives no answer: the status decides.
    Chain(session)
    for name in ("429 rate_limited", "503 service_unavailable", "no answer"):
        g = gate(session, health, account)
        session.routes[("POST", "/withdraw")], posts = held_then(g.answer, HELD_THEN[name])
        session.routes[("GET", "/balance")] = lambda req, g=g: (
            balance_body(account) if g.item is None else balance_body(account, withdraw=item_row("sending", g.item)))
        c = make_client(clock=Clock(time.time()))
        out = outcome(lambda: c.withdraw(1000).status)
        assert (out, len(posts), c._held_withdraw is not None) == ("sending", 2, True), name

    # A caller with its own retry loop sends each post and its sign-in once. A one-shot close post goes again
    # until its own end. No post goes past its end.
    c = make_client(clock=Clock(float(tk.T0)))
    sent = []

    def restarted(req):
        sent.append(c._clock())
        return 503, restarting_body(), {"Retry-After": "1"}

    until = 0.0  # each row's end: 3 s after its start
    # The first read of the round is refused: it reads as no view.
    session.routes[("GET", f"/rfqs/{LOOPED}")] = [(403, {"code": "forbidden", "error": "no"}),
                                                  {"rfq_id": LOOPED, "status": "signing"}]
    tk.Gate(session, form=tk.failover_form(c.address))
    b = tko.bid(c, tk.RFQ, tk.RATE)
    for name, path, call, posts, out in [
        ("novation", "/novations", lambda: _close._post_once_more(c, "/novations", {"client_novation_id": "n1"}), 2,
         STILL),
        ("close answer", f"/rfqs/{LOOPED}/close/answer",
         lambda: _close._post_quote(c, LOOPED, f"/rfqs/{LOOPED}/close/answer", {"rate": "5.4"}, QID, until), 3, None),
        ("close sign", f"/rfqs/{LOOPED}/close/sign", lambda: _close._post_sign(c, LOOPED, "0x01", "signing", until),
         2, False),
        ("close sign, no readable answer, then a refusal", f"/rfqs/{LOOPED}/close/sign!",
         lambda: _close._post_sign(c, LOOPED, "0x01", "signing", until), 2, True),
        ("close sign, then a refusal", f"/rfqs/{LOOPED}/close/sign#",
         lambda: _close._post_sign(c, LOOPED, "0x01", "signing", until), 2, True),
        ("close sign, 503 mark_unavailable, then a refusal", f"/rfqs/{LOOPED}/close/sign%",
         lambda: _close._post_sign(c, LOOPED, "0x01", "signing", until), 2, True),
        ("takeover sign", f"/rfqs/{tk.RFQ}/close/sign",
         lambda: tko.sign_award(c, tk.RFQ, bid=b, max_notional=tk.CAP), tko.SIGN_TRIES, STILL),
        ("close accept", f"/rfqs/{LOOPED}/accept", lambda: _close._accept_close(c, LOOPED, QID, until), 4, None),
        ("close decline", f"/rfqs/{LOOPED}/close/decline", lambda: _close._decline(c, LOOPED, QID, None, until), 4,
         None),
        ("takeover decline", f"/rfqs/{tk.RFQ}/close/decline", lambda: tko.decline(c, tk.RFQ, QID, until=until), 4,
         STILL),
    ]:
        sent.clear()
        session.routes[("POST", path.rstrip("#!%"))] = restarted if path[-1] not in "#!%" else (
            lambda req: (sent.append(c._clock()), (409, {"code": "conflict"}))[1] if sent else
            {"#": lambda a: a, "!": lambda a: (200, "?"),
             "%": lambda a: (503, {"code": "mark_unavailable", "error": "no mark"})}[path[-1]](restarted(req)))
        until = c._clock() + 3
        assert (outcome(call), len(sent)) == (out, posts), name
        assert name in ("novation", "takeover sign") or max(sent) <= until, name
    # The takeover bid goes again until the round's quote window ends.
    sent.clear()
    until = c._clock() + 3
    tk.Gate(session, form=tk.failover_form(c.address), rfq=tk.view(closes_at=int(until * 1000)))
    session.routes[("POST", f"/rfqs/{tk.RFQ}/quotes")] = restarted
    assert (outcome(lambda: tko.bid(c, tk.RFQ, tk.RATE)), len(sent), max(sent) <= until) == (STILL, 4, True)

    # A session client: its sign-in meets the restart for 3 s, and the close signature's end is 0.5 s away.
    # Nothing is posted.
    clk = Clock(float(tk.T0))
    sc = make_client(clock=clk)
    sc._gw.login, sc._gw._mono, start = True, clk, clk()
    me = account.address.lower()
    signed_in = {"token": TOKEN, "ttl_ms": 3_600_000, "custody": me, "signer": me}
    session.routes[("POST", "/session")] = lambda req: (
        (503, restarting_body(), {"Retry-After": "1"}) if clk() < start + 3 else signed_in)
    sent.clear()
    session.routes[("POST", f"/rfqs/{LOOPED}/close/sign")] = restarted
    assert (_close._post_sign(sc, LOOPED, "0x01", "signing", start + 0.5), sent) == (False, [])
