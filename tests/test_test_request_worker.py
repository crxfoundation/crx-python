"""The worker accepts only its own fixed test requests, through the signed trade path."""

import base64
import copy
import importlib
import os

import pytest

from crx import _eip712 as e7
from crx.errors import CrxError
from .conftest import Clock
from .test_quote_trade import Venue, HEAD, QID, RFQ, TXH, signed_posts
from .test_test_request import NOW, request_wire

RFQ2 = "0x" + "12" * 32


def worker_type():
    return importlib.import_module("crx.test_request_worker").TestRequestWorker


def add_request(session, venue, events, n, pair="USD/MXN"):
    """Serve one open test request on ``venue.rfq`` and its ``rfq.opened`` event."""
    v, rid = venue, venue.rfq
    v.rfq_body = {"pair": pair.replace("/", ""), "side": "buy", "notional": "100", "premium_bps": 0,
                  "expiry": (NOW + 4_500) * 1000}
    v.qe = NOW + 570
    v.leg = e7.leg_id_for(HEAD, v.qe)
    v.rate = "18.123456"
    wire = request_wire(rfq_id=rid, side=1, client_rfq_id=f"test-request-fixture-{n}", leg_id=v.leg, pair=pair)
    event = {"type": "rfq.opened", "seq": n, "data": copy.deepcopy(wire)}
    event["data"].pop("status")
    event["data"].pop("kind")
    events.append(event)

    def view(req):
        current = dict(wire, **v.view(req), status="accepted" if v.sig else wire["status"])
        if v.sig:
            current["quote"] = current["quote"] or v.row()
            current["quote"]["status"] = "accepted"
            current["quotes"][0]["status"] = "accepted"
        return current
    session.routes[("GET", f"/rfqs/{rid}")] = view
    session.routes[("GET", f"/rfqs/{rid}/accept-check")] = lambda req: {
        "ok": True, "rfq_id": rid, "quote_id": QID, "trade_template": v.draft}
    return wire


@pytest.fixture
def setup(make_client, session, health, markets):
    clock = Clock(NOW)
    c = make_client(clock=clock)
    v = Venue(session, health, markets, clock)
    events = []
    wire = add_request(session, v, events, 1)
    session.routes[("GET", "/trades")] = lambda req: {"trades": events, "seq": len(events)}
    return c, v, wire, events, session, clock


def test_worker_accepts_and_restart_does_not_accept_again(setup, make_client):
    c, venue, wire, events, session, clock = setup
    Worker = worker_type()
    assert len(Worker(c).run_once()) == 1
    assert len(signed_posts(session)) == 1
    assert venue.template["typed_data"]["message"]["notionalE6"] == "100000000"
    assert venue.template["typed_data"]["message"]["premiumBps"] == "0"
    check = next(x for x in session.calls if x["path"].endswith("accept-check"))
    assert check["query"] == {"quote_id": [QID]}
    restarted = make_client(clock=clock)
    assert Worker(restarted).run_once() == []
    assert len(signed_posts(session)) == 1
    assert not any(method == "eth_sendRawTransaction" for method, _ in session.rpc_calls)


def test_a_cloudflare_dns_page_on_trades_is_read_once_more_and_the_scan_goes_on(setup):
    c, venue, wire, events, session, clock = setup
    page = ("Cloudflare is unable to resolve the requested domain. The DNS records are missing, not yet "
            "propagated, or the origin DNS is refusing queries.")
    session.routes[("GET", "/trades")] = [(409, page), lambda req: {"trades": events, "seq": len(events)}]
    assert len(worker_type()(c).run_once()) == 1
    assert session.paths("GET").count("/trades") == 2


def test_worker_accepts_a_second_request_while_the_first_trade_is_pending(setup, health, markets):
    c, first, wire, events, session, clock = setup
    first.script = [("pending", TXH)]
    second = Venue(session, health, markets, clock, rfq=RFQ2)
    second.counter = (NOW + 60) * 1000  # the gateway's nonces rise per seat
    add_request(session, second, events, 2)
    trades = worker_type()(c).run_once()
    assert [t.rfq_id for t in trades] == [RFQ, RFQ2]
    assert first.sig is not None and second.sig is not None
    assert clock() < NOW + c._settle_wait  # no scan waits on a trade status


def test_worker_signs_each_market_and_reads_an_opened_test_again_only_from_its_expiry(
        make_client, session, health, markets):
    clock = Clock(NOW)
    c = make_client(clock=clock)
    events = []
    brl = Venue(session, health, markets, clock)
    add_request(session, brl, events, 1, pair="USD/BRL")
    php = Venue(session, health, markets, clock, rfq=RFQ2)
    php.counter = (NOW + 60) * 1000
    add_request(session, php, events, 2, pair="USD/PHP")
    session.routes[("GET", "/trades")] = lambda req: {"trades": events, "seq": len(events)}
    w = worker_type()(c)
    assert sorted(t.rfq_id for t in w.run_once()) == sorted([RFQ, RFQ2])
    opened = dict(request_wire(rfq_id=RFQ, side=1, client_rfq_id="test-request-fixture-1", leg_id=brl.leg,
                               pair="USD/BRL"), status="opened")
    session.routes[("GET", f"/rfqs/{RFQ}")] = lambda req: opened
    refused = dict(request_wire(rfq_id=RFQ2, side=1, client_rfq_id="test-request-fixture-2", leg_id=php.leg,
                                pair="USD/PHP"), status="accepted", trade_status="refused")
    session.routes[("GET", f"/rfqs/{RFQ2}")] = lambda req: refused
    w.run_once()
    assert RFQ2 in w._done and RFQ not in w._done
    reads = len([x for x in session.calls if x["path"] == f"/rfqs/{RFQ}"])
    w.run_once()
    assert len([x for x in session.calls if x["path"] == f"/rfqs/{RFQ}"]) == reads
    clock.t = NOW + 4_501
    w.run_once()
    w.run_once()
    assert len([x for x in session.calls if x["path"] == f"/rfqs/{RFQ}"]) == reads + 1
    clock.t = NOW + 4_562
    w.run_once()
    assert len([x for x in session.calls if x["path"] == f"/rfqs/{RFQ}"]) == reads + 2


def seed_file(tmp_path, name="pq.seed", mode=0o600, seed=b"\x5a" * 32):
    path = tmp_path / name
    path.touch(mode=0o600)
    path.write_bytes(seed)
    path.chmod(mode)
    return path


def test_worker_with_a_seed_file_signs_every_call_with_a_pq_part_and_without_one_sends_none(setup, tmp_path):
    from cryptography.hazmat.primitives.asymmetric import mldsa
    from crx import _pq
    from crx._http import rest_message

    w = importlib.import_module("crx.test_request_worker")
    c, venue, wire, events, session, clock = setup
    w.attach_pq(c, {})
    assert c._gw.pq is None
    w.TestRequestWorker(c).run_once()
    signed = [x for x in session.calls if "x-crx-sig" in x["headers"]]
    assert signed and not any("x-crx-pq-sig" in x["headers"] for x in session.calls)

    session.calls.clear()
    w.attach_pq(c, {w.ENV_PQ_SEED_FILE: str(seed_file(tmp_path))})
    pk = mldsa.MLDSA65PrivateKey.from_seed_bytes(b"\x5a" * 32).public_key().public_bytes_raw()
    w.TestRequestWorker(c).run_once()
    signed = [x for x in session.calls if "x-crx-sig" in x["headers"]]
    assert signed
    for x in signed:
        h = x["headers"]
        version, kid, sig = h["x-crx-pq-sig"].split(" ")
        assert (version, kid) == ("v1", f"kid={_pq.kid_of(pk)}")
        chain = int(h["x-crx-chain"]) if "x-crx-chain" in h else None
        msg = rest_message(x["method"], x["path"], h["x-crx-address"], c.address, int(h["x-crx-ts"]), x["raw"], chain)
        mldsa.MLDSA65PublicKey.from_public_bytes(pk).verify(
            base64.b64decode(sig[4:], validate=True), _pq.eip191_digest(msg), b"crx/sign-in/v1")


def test_a_seed_file_others_can_read_or_of_another_length_is_refused(tmp_path):
    w = importlib.import_module("crx.test_request_worker")
    kid = w.pq_signer_of_seed_file(seed_file(tmp_path, "ro", 0o400, b"\x01" * 32)).kid
    assert w.pq_signer_of_seed_file(seed_file(tmp_path, "hex", 0o600, b"01" * 32 + b"\n")).kid == kid
    for name, mode, seed, why in [("open", 0o644, b"\x01" * 32, "mode 644"), ("short", 0o600, b"\x01" * 31, "31 bytes"),
                                  ("hex2", 0o600, b"01" * 32 + b"\n\n", "66 bytes or more")]:
        with pytest.raises(CrxError) as refused:
            w.pq_signer_of_seed_file(seed_file(tmp_path, name, mode, seed))
        assert refused.value.code == "config" and why in str(refused.value), str(refused.value)
        assert "01" * 4 not in str(refused.value)
    with pytest.raises(CrxError, match="cannot be read"):
        w.pq_signer_of_seed_file(tmp_path / "absent")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFO on this OS")
def test_a_seed_path_that_is_a_fifo_is_refused_at_once(tmp_path):
    import threading

    w = importlib.import_module("crx.test_request_worker")
    fifo = tmp_path / "pq.seed"
    os.mkfifo(fifo, 0o600)
    got = []

    def load():
        try:
            w.pq_signer_of_seed_file(fifo)
        except CrxError as e:
            got.append(e)

    t = threading.Thread(target=load, daemon=True)
    t.start()
    t.join(5)
    if t.is_alive():  # a writer frees the blocked open, so the test fails instead of hanging
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
    assert not t.is_alive() and got, "the seed load waited on the FIFO"
    assert got[0].code == "config" and "not a regular file" in str(got[0]), str(got[0])


def test_bind_pq_days_binds_the_seed_key_and_scans_nothing(make_client, session, tmp_path, account):
    from cryptography.hazmat.primitives.asymmetric import mldsa
    from crx import _pq
    from crx.signer import recover

    w = importlib.import_module("crx.test_request_worker")
    c = make_client(clock=Clock(NOW))
    w.attach_pq(c, {w.ENV_PQ_SEED_FILE: str(seed_file(tmp_path))})
    pk = mldsa.MLDSA65PrivateKey.from_seed_bytes(b"\x5a" * 32).public_key().public_bytes_raw()
    session.routes[("POST", "/v1/pq-keys")] = (201, {"kid": _pq.kid_of(pk), "alg": "ML-DSA-65"})
    session.calls.clear()
    assert w.bind_pq(c, 90)["kid"] == _pq.kid_of(pk)
    assert [(x["method"], x["path"]) for x in session.calls] == [("POST", "/v1/pq-keys")]
    b = session.calls[0]["body"]
    assert b["expires_at"] == NOW + 90 * 86_400
    text = _pq.binding_text(b["address"], b["chain_id"], pk, b["expires_at"])
    assert recover(_pq.eip191_digest(text), bytes.fromhex(b["wallet_sig"][2:])) == account.address.lower()
    mldsa.MLDSA65PublicKey.from_public_bytes(base64.urlsafe_b64decode(b["mldsa_pub"] + "=" * (-len(b["mldsa_pub"]) % 4))).verify(
        base64.b64decode(b["mldsa_sig"]), text.encode(), b"crx/key-binding/v1")
    with pytest.raises(CrxError, match="1 to 366"):
        w.bind_pq(c, 367)
