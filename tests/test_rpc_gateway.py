"""The mainnet default RPC: the gateway's /rpc route, sent and authenticated like a REST call."""

import json
import logging

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct

import crx
from crx import _eip712 as e7
from crx._chain import Rpc, TxLog, send_tx
from crx._http import Gateway, rest_message
from crx.client import MAINNET_CORE

from .conftest import BASE, Pauses

CORE = MAINNET_CORE.lower()
TOKEN = "0x" + "a0" * 20
TX = "0x" + "ab" * 32
SIGNED = {"x-crx-address", "x-crx-ts", "x-crx-sig"}
TESTNET_RPC = "https://api.avax-test.network/ext/bc/C/rpc"
PLACEHOLDER = "https://eth-mainnet.example/v2/<api-key>"


def mainnet_health():
    return {"status": "ok", "chains": [{
        "key": "ethereum", "chain_id": 1, "core": CORE, "base_token": TOKEN,
        "domain": e7.h0x(e7.domain_separator(1, CORE)),
    }]}


def recover(h, raw):
    """Return the address that signed the CRX-REST-LOGIN message of ``POST /rpc`` over ``raw``."""
    msg = rest_message("POST", "/rpc", h["x-crx-address"], h.get("x-crx-signer", h["x-crx-address"]),
                       int(h["x-crx-ts"]), raw)
    return Account.recover_message(encode_defunct(text=msg), signature=h["x-crx-sig"]).lower()


class Node:
    """Answer ``POST /rpc`` as the gateway does: recover the signer over the exact body, then answer."""

    def __init__(self, answers):
        self.answers = answers
        self.seen = []  # (signer, headers, raw body)

    def __call__(self, req):
        h, raw = req["headers"], req["raw"]
        self.seen.append((recover(h, raw) if "x-crx-sig" in h else None, h, raw))
        call = json.loads(raw)
        out = self.answers[call["method"]]
        out = out(call["params"]) if callable(out) else out
        if isinstance(out, tuple):
            return out
        return {"jsonrpc": "2.0", "id": call["id"], "result": out}


CHAIN = {"eth_chainId": "0x1", "eth_getCode": lambda p: "0x6080" if p[0].lower() == CORE else "0x"}


@pytest.fixture(autouse=True)
def no_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no .env file
    for k in ("CRX_ALLOW_MAINNET", "CRX_BASE", "CRX_RPC", "CRX_STATE_DIR", "CRX_WALLET_PK", "CRX_WALLET_PK_FILE"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def gw_session(session):
    session.routes[("GET", "/health")] = mainnet_health()
    return session


def main(session, tmp_path, account, **kw):
    args = dict(key=account.key.hex(), network="mainnet", allow_mainnet=True, base_url=BASE,
                state_dir=tmp_path / "state", session=session)
    args.update(kw)
    return crx.Client(**args)


def rpc_calls(session):
    return [c for c in session.calls if c["path"] == "/rpc"]


def test_the_health_pins_stand_and_no_chain_probe_goes_to_the_gateway(gw_session, tmp_path, account):
    gw_session.routes[("POST", "/rpc")] = Node(CHAIN)
    c = main(gw_session, tmp_path, account)
    assert c._chain_ready()["core"] == CORE and c._chain_ready()["chain_id"] == 1
    assert rpc_calls(gw_session) == [] and gw_session.rpc_calls == []
    gw_session.routes[("GET", "/health")]["chains"][0]["chain_id"] = 43113
    with pytest.raises(crx.ConfigError, match="chain 1"):
        main(gw_session, tmp_path, account)._chain_ready()


def test_gateway_calls_are_signed_over_the_bytes_sent(gw_session, tmp_path, account):
    node = Node(CHAIN)
    gw_session.routes[("POST", "/rpc")] = node
    c = main(gw_session, tmp_path, account)
    assert c._rpc.int("eth_chainId") == 1 and c._rpc("eth_getCode", CORE, "latest") == "0x6080"
    calls = rpc_calls(gw_session)
    assert [json.loads(k["raw"])["method"] for k in calls] == ["eth_chainId", "eth_getCode"]
    assert gw_session.rpc_calls == []  # nothing went to an RPC of the user's own
    me = account.address.lower()
    for (signer, h, raw), call in zip(node.seen, calls):
        assert SIGNED <= set(h) and "x-crx-signer" not in h and "x-crx-session" not in h
        assert signer == me and h["x-crx-address"] == me
        assert call["method"] == "POST" and h["content-type"] == "application/json"
        body = json.loads(raw)
        assert raw == json.dumps(body, separators=(",", ":")).encode()
        assert list(body) == ["jsonrpc", "id", "method", "params"] and body["jsonrpc"] == "2.0"
        assert type(body["id"]) is int and 1 <= body["id"] < 2**31
        # The signature covers the body: one changed byte recovers another address.
        assert recover(h, raw.replace(b'"2.0"', b'"2.1"')) != me
    assert json.loads(node.seen[1][2])["params"] == [CORE, "latest"]
    assert len({json.loads(raw)["id"] for _, _, raw in node.seen}) == 2  # a random id per call
    assert len({h["x-crx-ts"] for _, h, _ in node.seen}) == 2


class Custodian:
    """A custodian signer: EIP-191 messages only."""

    def __init__(self, account):
        self.a, self.address = account, account.address

    def sign_message(self, message):
        return self.a.sign_message(encode_defunct(primitive=message)).signature

    def sign_typed_data(self, td):
        raise AssertionError("no typed data on this path")


def test_a_custodian_signer_sends_its_session_token(gw_session, tmp_path, account):
    me = account.address.lower()
    gw_session.routes[("POST", "/session")] = {"token": "ab" * 32, "custody": me, "signer": me, "ttl_ms": 3_600_000}
    node = Node(CHAIN)
    gw_session.routes[("POST", "/rpc")] = node
    c = main(gw_session, tmp_path, account, key=None, signer=Custodian(account))
    assert c._rpc.int("eth_chainId") == 1 and c._rpc.int("eth_chainId") == 1
    assert gw_session.paths("POST") == ["/session", "/rpc", "/rpc"]
    assert all(h["x-crx-session"] == "ab" * 32 and not SIGNED & set(h) for _, h, _ in node.seen)


def refusing_tokens(node, refused):
    """Return a POST /rpc route that answers 401 to a session token in ``refused`` and passes others to ``node``."""
    def rpc(req):
        if req["headers"]["x-crx-session"] in refused:
            return (401, {"code": "unauthorized", "error": "session token expired"})
        return node(req)
    return rpc


def test_a_401_on_the_session_token_mints_one_new_token_and_sends_once_more(gw_session, tmp_path, account):
    me = account.address.lower()
    tokens = [{"token": t * 32, "custody": me, "signer": me, "ttl_ms": 3_600_000} for t in ("ab", "cd", "ef", "01")]
    gw_session.routes[("POST", "/session")] = tokens
    gw_session.routes[("POST", "/rpc")] = refusing_tokens(Node(CHAIN), {"ab" * 32, "ef" * 32, "01" * 32})
    c = main(gw_session, tmp_path, account, key=None, signer=Custodian(account))
    assert c._rpc.int("eth_chainId") == 1
    assert [x["headers"]["x-crx-session"] for x in rpc_calls(gw_session)] == ["ab" * 32, "cd" * 32]
    gw_session.calls.clear()
    with pytest.raises(crx.AuthError):  # the new token is refused too: no third post
        main(gw_session, tmp_path, account, key=None, signer=Custodian(account))._rpc("eth_chainId")
    assert gw_session.paths("POST") == ["/session", "/rpc", "/session", "/rpc"]


@pytest.mark.parametrize("network,want", [("mainnet", BASE + "/rpc"), ("testnet", TESTNET_RPC)])
def test_a_placeholder_crx_rpc_is_ignored_with_one_line(gw_session, tmp_path, account, monkeypatch, caplog,
                                                        network, want):
    monkeypatch.setenv("CRX_RPC", PLACEHOLDER)
    with caplog.at_level(logging.WARNING, logger="crx"):
        c = main(gw_session, tmp_path, account, network=network)
    assert c._rpc._url == want and c._rpc.on_gateway is (network == "mainnet")
    # The start-up line of a seat with no post-quantum key (0.6.2) is its own behaviour (test_pq.py).
    assert [m for m in (r.getMessage() for r in caplog.records) if "post-quantum key" not in m] == [
        "CRX_RPC holds a placeholder (< or >) and is ignored"]
    assert "example" not in caplog.text and "api-key" not in caplog.text


def gateway_rpc(session, account, sleep=None):
    gw = Gateway(BASE, account, session)
    gw.sleep = sleep if sleep is not None else Pauses()
    return gw, Rpc(BASE + "/rpc", session, gateway=gw)


RPC_403 = (403, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "The method is not allowed."}})


@pytest.mark.parametrize("answer,err,words,details", [
    ((401, {"code": "unauthorized", "error": "bad signature"}), crx.AuthError, "bad signature", {}),
    (RPC_403, crx.AuthError, "The method is not allowed.", {"rpc_code": -32601}),
    ((403, {"code": "not_whitelisted", "error": "The seat is not whitelisted."}), crx.NotWhitelisted,
     "The seat is not whitelisted.", {}),
    ((404, {"code": "not_found", "error": "no route"}), crx.CrxError, "no route", {}),
    ((302, "", {"Location": "https://elsewhere.test/rpc"}), crx.CrxError, "HTTP 302 from gateway.test", {}),
    ((503, {"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": "Busy."}}, {"Retry-After": "5"}),
     crx.ServerError, "Busy.", {}),
], ids=["401", "403-rpc", "403-whitelist", "404", "302", "503"])
def test_any_answer_but_200_raises_the_typed_gateway_error(session, account, answer, err, words, details):
    session.routes[("POST", "/rpc")] = answer
    gw, rpc = gateway_rpc(session, account)
    with pytest.raises(err) as ei:
        rpc("eth_chainId")
    assert type(ei.value) is err and str(ei.value) == words and ei.value.status == answer[0]
    assert ei.value.details["method"] == "eth_chainId" and gw.sleep == [] and len(session.calls) == 1
    assert details.items() <= ei.value.details.items()


def send_chain(receipts, counts=None, **edit):
    """Return (node, sent raw txs) for one send. ``counts`` scripts (latest, pending) nonce reads."""
    sent = []
    counts = counts if counts is not None else [(7, 7)]

    def send(p):
        sent.append(p[0])
        return TX

    def count(p):
        latest, pending = counts[0] if len(counts) == 1 else counts.pop(0) if p[1] == "pending" else counts[0]
        return hex(latest if p[1] == "latest" else pending)

    answers = {
        "eth_call": "0x", "eth_estimateGas": hex(100_000), "eth_getTransactionCount": count,
        "eth_getBlockByNumber": {"number": "0x10", "baseFeePerGas": hex(10**9)},
        "eth_maxPriorityFeePerGas": hex(10**8), "eth_sendRawTransaction": send,
        "eth_getTransactionReceipt": lambda p: receipts.pop(0),
        "eth_getTransactionByHash": None,
    }
    answers.update(edit)
    return Node(answers), sent


def test_nonce_and_receipt_reads_on_the_gateway_rpc_pause_4_s(session, account):
    node, sent = send_chain([None, None, {"status": "0x1"}], counts=[(7, 8), (8, 8)])
    session.routes[("POST", "/rpc")] = node
    pauses = Pauses()
    _, rpc = gateway_rpc(session, account, pauses)
    assert send_tx(rpc, account, 1, "approve", TOKEN, "0x", sleep=pauses) == TX
    assert pauses == [4.0, 4.0, 4.0] and len(sent) == 1  # one nonce pause, two receipt pauses
    assert all(signer == account.address.lower() for signer, _, _ in node.seen)


@pytest.mark.parametrize("where", ["eth_call", "eth_estimateGas", "eth_maxPriorityFeePerGas"])
def test_a_429_is_never_a_revert_or_a_zero_tip(session, account, where):
    node, sent = send_chain([{"status": "0x1"}], **{where: (429, {"code": "rate_limited"}, {"Retry-After": "1"})})
    session.routes[("POST", "/rpc")] = node
    pauses = Pauses()
    _, rpc = gateway_rpc(session, account, pauses)
    with pytest.raises(crx.RateLimited):
        send_tx(rpc, account, 1, "approve", TOKEN, "0x", sleep=pauses)
    assert sent == [] and pauses == [1]


def test_a_5xx_to_a_send_is_tracked_by_its_hash(session, account, tmp_path):
    node, sent = send_chain([None, {"status": "0x1"}],
                            eth_sendRawTransaction=(503, {"code": "service_unavailable", "error": "Busy."}))
    session.routes[("POST", "/rpc")] = node
    pauses = Pauses()
    _, rpc = gateway_rpc(session, account, pauses)
    log = TxLog(tmp_path / "txs.json")
    h = send_tx(rpc, account, 1, "approve", TOKEN, "0x", sleep=pauses, log=log)
    assert h.startswith("0x") and len(h) == 66 and h != TX and [r["hash"] for r in log.rows()] == [h]
    receipts = [json.loads(raw)["params"] for _, _, raw in node.seen if b"eth_getTransactionReceipt" in raw]
    assert receipts == [[h], [h]] and pauses == [4.0]


def refusing_later_receipt_reads(node):
    """Return a POST /rpc route that answers RPC_403 to each receipt read after the first; ``node`` answers the rest."""
    reads = []

    def answer(req):
        if json.loads(req["raw"])["method"] == "eth_getTransactionReceipt":
            reads.append(1)
            if len(reads) > 1:
                return RPC_403
        return node(req)
    return answer


def test_a_refused_receipt_read_after_the_send_raises_send_unknown(session, account):
    node, sent = send_chain([None])
    session.routes[("POST", "/rpc")] = refusing_later_receipt_reads(node)
    pauses = Pauses()
    _, rpc = gateway_rpc(session, account, pauses)
    with pytest.raises(crx.SendUnknown) as ei:
        send_tx(rpc, account, 1, "approve", TOKEN, "0x", sleep=pauses)
    d = ei.value.details
    assert d["tx"] == TX and d["txs"] == [TX] and d["cause"] == "unauthorized"
    assert len(sent) == 1 and pauses == [4.0]
