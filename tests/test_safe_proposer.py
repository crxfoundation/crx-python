"""SafeProposer: the CRX review, the SafeTx hash check, the record and the Safe Transaction Service proposal."""

from __future__ import annotations

import copy
import json
import pickle
from urllib.parse import parse_qs, urlsplit

import pytest
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_checksum_address

import crx
from crx.safe import SafeProposer

from .conftest import Resp

DISCOVER = "https://discover.test"
AGENT = "crxca_0123456789abcdef_" + "A" * 43
SAFE = to_checksum_address("0x" + "5a" * 20)
TARGET = to_checksum_address("0x" + "c0" * 20)
OWNER1, OWNER2, DELEGATE, STRANGER = (Account.from_key(bytes([n]) * 32) for n in (1, 2, 3, 4))
NOW = 1_800_000_000.0
SERVICE = "/tx-service/eth"
TX = {"to": TARGET, "value": "0", "data": "0x8d80ff0a" + "00" * 36, "operation": 0, "safeTxGas": "0",
      "baseGas": "0", "gasPrice": "0", "gasToken": "0x" + "00" * 20, "refundReceiver": "0x" + "00" * 20, "nonce": "7"}
SAFE_TX_TYPES = [
    {"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}, {"name": "data", "type": "bytes"},
    {"name": "operation", "type": "uint8"}, {"name": "safeTxGas", "type": "uint256"},
    {"name": "baseGas", "type": "uint256"}, {"name": "gasPrice", "type": "uint256"},
    {"name": "gasToken", "type": "address"}, {"name": "refundReceiver", "type": "address"},
    {"name": "nonce", "type": "uint256"},
]


def digest(td: dict) -> bytes:
    """The EIP-712 digest of ``td``, by eth_account: no SDK code."""
    m = encode_typed_data(full_message=td)
    return keccak(b"\x19" + m.version + m.header + m.body)


def safe_hash(safe: str, chain_id: int, tx: dict) -> str:
    message = {k: (int(v) if k in ("value", "safeTxGas", "baseGas", "gasPrice", "nonce") else v) for k, v in tx.items()}
    td = {"types": {"EIP712Domain": [{"name": "chainId", "type": "uint256"},
                                     {"name": "verifyingContract", "type": "address"}], "SafeTx": SAFE_TX_TYPES},
          "primaryType": "SafeTx", "domain": {"chainId": chain_id, "verifyingContract": safe}, "message": message}
    return "0x" + digest(td).hex()


def review_of(safe: str = SAFE, chain_id: int = 1, tx: dict = TX) -> dict:
    h = safe_hash(safe, chain_id, tx)
    return {"plan": {"title": "Change the approvals", "safe": safe}, "safeTxHash": h, "nonce": int(tx["nonce"]),
            "review": "0x" + "ab" * 32, "safe": safe, "chainId": chain_id, "tx": copy.deepcopy(tx)}


class Net:
    """Serve ``routes[(METHOD, host, path)]``: a body (200), a ``(status, body[, headers])`` tuple or a callable."""

    def __init__(self):
        self.routes: dict = {}
        self.calls: list = []

    def request(self, method, url, headers=None, data=None, timeout=None, allow_redirects=True, **kw):
        assert allow_redirects is False
        u = urlsplit(url)
        call = {"method": method, "host": u.hostname, "path": u.path, "query": parse_qs(u.query),
                "headers": headers or {}, "body": json.loads(data) if data else None}
        self.calls.append(call)
        spec = self.routes.get((method, u.hostname, u.path))
        if callable(spec):
            spec = spec(call)
        if spec is None:
            return Resp(404, {"detail": "Not found."}, url=url)
        return Resp(*spec, url=url) if isinstance(spec, tuple) else Resp(200, spec, url=url)

    def writes(self):
        return [(c["host"], c["path"], (c["body"] or {}).get("create")) for c in self.calls if c["method"] != "GET"]


def venue(review: dict | None = None, *, service: str = SERVICE, owners=(OWNER1, OWNER2), delegates=None,
          safe: str = SAFE) -> Net:
    net = Net()
    review = review or review_of()
    net.routes[("POST", "discover.test", "/api/discover/multisig/decisions")] = lambda c: (
        (201, {"safeTxHash": review["safeTxHash"]}) if c["body"].get("create") is True else (200, review))
    net.routes[("GET", "api.safe.global", f"{service}/api/v1/safes/{safe}/")] = {
        "address": safe, "nonce": 7, "threshold": 2, "owners": [o.address for o in owners]}
    rows = delegates if delegates is not None else [
        {"safe": safe, "delegate": DELEGATE.address, "delegator": OWNER1.address, "label": "CRX proposer",
         "expiryDate": None}]
    net.routes[("GET", "api.safe.global", f"{service}/api/v2/delegates/")] = {"count": len(rows), "results": rows}
    net.routes[("POST", "api.safe.global", f"{service}/api/v2/safes/{safe}/multisig-transactions/")] = (201, "")
    return net


def proposer(net: Net, account=DELEGATE, **kw) -> SafeProposer:
    p = SafeProposer(AGENT, key=account.key.hex(), url=DISCOVER, session=net, env=lambda _n: None, **kw)
    p._clock = lambda: NOW
    return p


REVIEW = ("discover.test", "/api/discover/multisig/decisions", None)
RECORD = ("discover.test", "/api/discover/multisig/decisions", True)
QUEUE = ("api.safe.global", f"{SERVICE}/api/v2/safes/{SAFE}/multisig-transactions/", None)


def test_propose_reviews_records_then_queues_with_the_delegate_mark_only():
    net = venue()
    r = proposer(net).propose("wallet-keys", {"change": "approvals", "approvals": "3"})
    h = review_of()["safeTxHash"]
    assert net.writes() == [REVIEW, RECORD, QUEUE]
    review, record = (c["body"] for c in net.calls if c["host"] == "discover.test")
    assert review == {"action": "wallet-keys", "values": {"change": "approvals", "approvals": "3"}, "safe": "committee"}
    assert record == {**review, "review": "0x" + "ab" * 32, "create": True}
    for c in net.calls:
        auth = c["headers"].get("authorization")
        assert auth == (f"Bearer {AGENT}" if c["host"] == "discover.test" else None)
    sent = net.calls[-1]["body"]
    assert sent["contractTransactionHash"] == h and sent["sender"] == DELEGATE.address
    assert {k: sent[k] for k in TX} == {**TX, "data": TX["data"].lower()}
    assert Account._recover_hash(bytes.fromhex(h[2:]), signature=sent["signature"]) == DELEGATE.address
    assert (r.safe_tx_hash, r.safe, r.chain_id, r.nonce, r.title, r.recorded, r.proposed) == (
        h, SAFE, 1, 7, "Change the approvals", True, True)
    assert r.queue_url == f"https://app.safe.global/transactions/tx?safe=eth:{SAFE}&id=multisig_{SAFE}_{h}"


def test_a_tx_that_misses_its_safe_tx_hash_is_refused_before_any_record():
    bad = []
    for edit in ({"data": "0x00"}, {"to": OWNER2.address}, {"nonce": "8"}, {"value": "1"}, {"operation": 1}):
        review = review_of()
        review["tx"].update(edit)
        bad.append(review)
    bad += [{**review_of(), "safe": to_checksum_address("0x" + "5b" * 20)}, {**review_of(), "chainId": 11155111}]
    for review in bad:
        net = venue(review)
        with pytest.raises(crx.HashMismatch):
            proposer(net).propose("wallet-keys", {})
        assert net.writes() == [REVIEW], review


def test_dry_run_records_and_queues_nothing():
    net = venue()
    r = proposer(net).propose("stop-all", {}, safe="emergency", dry_run=True)
    assert net.writes() == [REVIEW]
    assert (r.recorded, r.proposed, r.safe_tx_hash) == (False, False, review_of()["safeTxHash"])


def test_only_a_delegate_key_proposes_and_an_owner_key_is_refused():
    other_safe = to_checksum_address("0x" + "77" * 20)
    row = {"safe": SAFE, "delegate": DELEGATE.address, "delegator": OWNER1.address, "label": "x", "expiryDate": None}
    cases = [
        (OWNER1, None, crx.OwnerKeyRefused),
        (STRANGER, None, crx.NotDelegate),
        (DELEGATE, [{**row, "expiryDate": "2020-01-01T00:00:00Z"}], crx.NotDelegate),
        (DELEGATE, [{**row, "safe": other_safe}], crx.NotDelegate),
        (DELEGATE, [{**row, "delegator": STRANGER.address}], crx.NotDelegate),
        (DELEGATE, [{**row, "safe": None, "expiryDate": "2099-01-01T00:00:00Z"}], None),
        (DELEGATE, None, None),
    ]
    for account, rows, refused in cases:
        net = venue(delegates=rows)
        if refused is None:
            assert proposer(net, account).propose("wallet-keys", {}).proposed
            continue
        with pytest.raises(refused) as e:
            proposer(net, account).propose("wallet-keys", {})
        assert net.writes() == [REVIEW], (account.address, rows)
        if refused is crx.OwnerKeyRefused:
            assert "add_delegate()" in str(e.value)
        net = venue(delegates=rows)
        with pytest.raises(refused):
            proposer(net, account).propose_tx(SAFE, 1, {"to": TARGET, "nonce": 7})
        assert net.writes() == []


def test_a_chain_with_no_safe_tx_service_is_refused_before_any_send():
    for chain_id, short in ((1, "eth"), (11155111, "sep"), (84532, "basesep"), (43114, "avax"), (43113, None)):
        net = venue(review_of(chain_id=chain_id), service=f"/tx-service/{short}")
        if short is None:
            with pytest.raises(crx.ChainNotServed):
                proposer(net).propose_tx(SAFE, chain_id, {"to": TARGET, "nonce": 7})
            assert net.calls == []
            with pytest.raises(crx.ChainNotServed):
                proposer(net).propose("wallet-keys", {})
            assert net.writes() == [REVIEW]
            continue
        r = proposer(net).propose_tx(SAFE, chain_id, {"to": TARGET, "nonce": 7})
        assert net.writes() == [("api.safe.global", f"/tx-service/{short}/api/v2/safes/{SAFE}/multisig-transactions/",
                                 None)]
        assert r.queue_url.startswith(f"https://app.safe.global/transactions/tx?safe={short}:{SAFE}&")
    net = Net()
    seen = []
    net.request = lambda method, url, **kw: seen.append(url) or Resp(404, {"detail": "Not found."}, url=url)
    with pytest.raises(crx.SafeNotIndexed):
        proposer(net, tx_service_url="https://own-service.test").propose_tx(SAFE, 43113, {"to": TARGET, "nonce": 7})
    assert seen == [f"https://own-service.test/api/v1/safes/{SAFE}/"]


DECISIONS_REFUSALS = [
    (400, {"error": "Choose a change."}, {}, crx.BadRequest),
    (400, {"error": "Choose a Safe."}, {}, crx.BadRequest),
    (401, {"error": "Agent key not valid.", "code": "key_not_valid"}, {}, crx.AuthError),
    (404, {"error": "Not found."}, {}, crx.ConfigError),
    (409, {"error": "This change does not apply now."}, {}, crx.ChangeNotNow),
    (409, {"error": "Safe details changed. Refresh and review again."}, {}, crx.SafeChanged),
    (409, {"error": "This change already waits for signatures."}, {}, crx.AlreadyWaiting),
    (429, {"error": "Request limit reached. Retry after one minute.", "code": "rate_limited"}, {"Retry-After": "60"},
     crx.RateLimited),
    (503, {"error": "Owner check unavailable. Retry.", "code": "owners_unavailable"}, {}, crx.ServiceUnavailable),
    (503, {"error": "Proposal unavailable. Review again to retry."}, {}, crx.ServiceUnavailable),
]


def test_each_decisions_refusal_raises_its_own_error_and_nothing_follows():
    for status, body, headers, cls in DECISIONS_REFUSALS:
        for at in ("review", "record"):
            net = venue()
            served = (status, body, headers)
            net.routes[("POST", "discover.test", "/api/discover/multisig/decisions")] = (
                served if at == "review" else
                lambda c, s=served: s if c["body"].get("create") else (200, review_of()))
            with pytest.raises(cls) as e:
                proposer(net).propose("wallet-keys", {})
            assert e.value.status == status
            assert net.writes() == ([REVIEW] if at == "review" else [REVIEW, RECORD]), (status, body, at)
            if cls is crx.RateLimited:
                assert e.value.retry_after == 60


SERVICE_REFUSALS = [
    (422, {"nonFieldErrors": [f"Sender={DELEGATE.address} is not an owner or delegate. Current owners=[]"]},
     crx.NotDelegate),
    (422, {"nonFieldErrors": ["Tx with nonce=7 for safe=0x already executed in tx-hash=0x01"]}, crx.ServiceRefused),
    (400, {"signature": ["Ensure this field has at least 65 characters."]}, crx.ServiceRefused),
    (429, "slow down", crx.RateLimited),
    (502, "<html>bad gateway</html>", crx.ServerError),
]


def test_a_safe_tx_service_refusal_surfaces_with_its_reason():
    for status, body, cls in SERVICE_REFUSALS:
        net = venue()
        net.routes[("POST", "api.safe.global", f"{SERVICE}/api/v2/safes/{SAFE}/multisig-transactions/")] = (status, body)
        with pytest.raises(cls) as e:
            proposer(net).propose("wallet-keys", {})
        assert net.writes() == [REVIEW, RECORD, QUEUE]
        h = review_of()["safeTxHash"]
        assert (e.value.status, e.value.details["safe_tx_hash"], e.value.details["recorded"]) == (status, h, True)
        assert f"propose_recorded('{h}')" in str(e.value)
        if isinstance(body, dict):
            assert next(iter(body.values()))[0][:40] in str(e.value)
    net = venue()
    del net.routes[("GET", "api.safe.global", f"{SERVICE}/api/v1/safes/{SAFE}/")]
    with pytest.raises(crx.SafeNotIndexed):
        proposer(net).propose("wallet-keys", {})
    assert net.writes() == [REVIEW]


def test_a_recorded_proposal_is_queued_again_from_its_hash():
    review = review_of()
    h = review["safeTxHash"]
    entry = {"title": "Change the approvals", "safe": SAFE, "chainId": 1, "nonce": 7, "safeTxHash": h,
             "createdAt": "2026-12-11T20:00:00.000Z", "createdBy": "agent", "tx": {**TX, "nonce": 7}}
    net = venue()
    net.routes[("GET", "discover.test", "/api/discover/multisig/decisions")] = entry
    r = proposer(net).propose_recorded(h)
    assert net.calls[0]["query"] == {"proposal": [h]}
    assert net.writes() == [QUEUE] and (r.recorded, r.proposed, r.title) == (True, True, "Change the approvals")
    net = venue()
    net.routes[("GET", "discover.test", "/api/discover/multisig/decisions")] = {**entry, "tx": {**TX, "nonce": 8}}
    with pytest.raises(crx.HashMismatch):
        proposer(net).propose_recorded(h)
    assert net.writes() == []


def test_delegate_add_and_remove_are_signed_by_the_owner_key():
    base = "/tx-service/basesep"
    net = venue(service=base)
    net.routes[("POST", "api.safe.global", f"{base}/api/v2/delegates/")] = (201, {})
    served = [(204, ""), (404, "")]
    net.routes[("DELETE", "api.safe.global", f"{base}/api/v2/delegates/{DELEGATE.address}/")] = lambda c: served.pop(0)
    owner = proposer(net, OWNER1)
    owner.add_delegate(SAFE, 84532, DELEGATE.address.lower())
    td = {"types": {"EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                                     {"name": "chainId", "type": "uint256"}],
                    "Delegate": [{"name": "delegateAddress", "type": "address"}, {"name": "totp", "type": "uint256"}]},
          "primaryType": "Delegate", "domain": {"name": "Safe Transaction Service", "version": "1.0", "chainId": 84532},
          "message": {"delegateAddress": DELEGATE.address, "totp": int(NOW) // 3600}}
    added = net.calls[-1]["body"]
    assert {k: added[k] for k in ("safe", "delegate", "delegator")} == {
        "safe": SAFE, "delegate": DELEGATE.address, "delegator": OWNER1.address}
    assert Account._recover_hash(digest(td), signature=added["signature"]) == OWNER1.address
    assert owner.remove_delegate(SAFE, 84532, DELEGATE.address) is True
    removed = net.calls[-1]["body"]
    assert removed["delegator"] == OWNER1.address
    assert Account._recover_hash(digest(td), signature=removed["signature"]) == OWNER1.address
    assert owner.remove_delegate(SAFE, 84532, DELEGATE.address) is False
    before = len(net.writes())
    with pytest.raises(crx.ConfigError):
        owner.add_delegate(SAFE, 84532, OWNER2.address)
    assert len(net.writes()) == before


def test_no_key_shows_in_a_message_a_repr_or_a_pickle():
    secrets = (AGENT, AGENT.split("_")[2], DELEGATE.key.hex(), DELEGATE.key.hex()[2:])
    net = venue()
    net.routes[("POST", "discover.test", "/api/discover/multisig/decisions")] = (401, {"error": "Agent key not valid."})
    p = proposer(net, tx_service_api_key="svc-key-123")
    texts = [repr(p), str(p)]
    for call in (lambda: p.propose("wallet-keys", {}), lambda: SafeProposer(AGENT[:-1] + "!", env=lambda _n: None),
                 lambda: SafeProposer(key="0x" + "zz" * 32, env=lambda _n: None)):
        with pytest.raises(crx.CrxError) as e:
            call()
        texts += [str(e.value), repr(e.value)]
    down = Net()
    down.request = lambda *a, **kw: (_ for _ in ()).throw(__import__("requests").ConnectionError(f"{AGENT} {DELEGATE.key.hex()}"))
    with pytest.raises(crx.NetworkError) as e:
        proposer(down, tx_service_api_key="svc-key-123").propose("wallet-keys", {})
    texts += [str(e.value), repr(e.value)]
    with pytest.raises(TypeError):
        pickle.dumps(p)
    for t in texts:
        assert not any(s in t for s in (*secrets, "svc-key-123")), t
    assert DELEGATE.address in repr(p)


def test_the_safe_tx_hash_equals_the_safe_contract_hash():
    # Safe 1.4.1 on Base Sepolia, getTransactionHash read from the contract on 2026-12-11.
    tx = crx.safe.safe_tx_of({"to": "0x43912878A957d38b1b2897eA72d05EeF10739867", "nonce": 0}, defaults=True)
    assert crx.safe.safe_tx_hash("0x2843434c9C89926F15bE666f38aecF11226a36b6", 84532, tx) == (
        "0x12a389c7d0734f28000b0b97d0fa40d0349cc2345cb53460dc6350a48cbabd97")
