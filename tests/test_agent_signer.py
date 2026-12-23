"""The agent's local signer: what it signs, what it refuses, and the owner's approval."""

import json

import pytest
from eth_account import Account
from eth_account.messages import _hash_eip191_message, encode_typed_data

from crx import _eip712 as e7
from crx.agent_signer import Desk, agent_typed, answer
from crx.errors import RefusedToSign

CORE = "0x" + "c0" * 20
NOW = 1_800_000_000.0
KEY = "SHA256:" + "A" * 43
LIMITS = {"service": "https://agent.test", "chain_id": 43113, "core": CORE, "key": KEY, "ssh_key": "/none", "hosts": ["agent.test"],
          "kind": "trade", "pairs": ["USD/MXN", "EUR/USD"], "per_act": "1000", "per_day": "1500", "days": 7}


class Http:
    """The agent service: keeps each call and answers it."""

    def __init__(self):
        self.calls, self.edit, self.live = [], {}, True

    def post(self, url, json, **_):  # noqa: A002
        self.calls.append((url.rsplit("/", 1)[1], json))
        out = {"live": self.live and json.get("nonce") == int(NOW * 1000)}
        if url.endswith("/mandate-text"):
            out = {"message": {"summary": "Agent trades EUR/USD, USD/MXN. Up to USD 1,000 each, USD 1,500 in 24 hours. No withdrawal. Until 2027-01-22 08:00 UTC.", "account": json["account"], "key": KEY, "kind": "trade", "targets": "EUR/USD,USD/MXN",
                               "perActUsdE6": "1000000000", "perDayUsdE6": "1500000000", "expiry": int(NOW) + 7 * 86400,
                               "nonce": int(NOW * 1000), **self.edit}}
        return type("R", (), {"status_code": 200, "json": lambda self: out})()


@pytest.fixture
def desk(tmp_path):
    d = Desk(tmp_path, Account.create(), http=Http(), clock=lambda: d.t)
    d.t = NOW
    d.approve(LIMITS)
    return d


def trade(pair="USD/MXN", notional="1000", rate="18.5", leg="ab", chain=43113, ends=120, at=0, **edit):
    n, r, end = e7.scaled6(notional), e7.scaled6(rate), int(NOW) + 7200
    msg = e7.trade_message(pair, 1, n, r, 0, end, "0x" + "11" * 32, e7.leg_id_for(bytes.fromhex(leg * 24), int(NOW) + at + ends), int(NOW * 1000), "0x" + "22" * 32, None)
    return e7.typed_data("Trade", chain, CORE, {**msg, **edit})


def test_approve_signs_the_owners_limits_and_sends_the_login_to_the_service(desk):
    calls = dict(desk.http.calls)
    body = calls["mandate"]
    td = agent_typed("AgentMandate", body["message"])
    who = Account._recover_hash(_hash_eip191_message(encode_typed_data(full_message=td)), signature=body["signature"])
    assert who == desk.signer._account.address and calls["connect"]["account"] == who.lower()
    for edit in ({"perDayUsdE6": "9000000000"}, {"summary": "Agent reads this account."}):
        desk.http.edit = edit
        with pytest.raises(RefusedToSign, match="not these limits"):
            desk.approve(LIMITS)


def test_signs_a_trade_inside_the_limits_and_counts_each_new_signature(desk):
    td = trade()
    for _ in range(2):
        sig = desk.sign(td)["signature"]
        assert Account._recover_hash(e7.typed_digest(td), signature=sig) == desk.signer._account.address
    desk.sign(trade(notional="500", ownNonce=str(int(NOW * 1000) + 1)))
    with pytest.raises(RefusedToSign, match="24-hour"):
        desk.sign(trade(notional="0.01", leg="ef"))
    with open(desk.dir / "signed.jsonl", "a") as f:
        f.write('{"at"')  # a write cut off
    for wait, ok in ((86_400, False), (86_400 + 900, True)):  # a quote signed at its first second is good for fifteen minutes
        desk.t = NOW + wait
        td = trade(notional="1000", leg="ef", at=wait)
        if ok:
            desk.sign(td)
        else:
            with pytest.raises(RefusedToSign, match="24-hour"):
                desk.sign(td)


@pytest.mark.parametrize("td", [
    trade(notional="1000.01"), trade(pair="USD/BRL"), trade(pair="EUR/USD", notional="900", rate="1.2"), trade(chain=1),
    trade(summary="buy 1 USD"), trade(premiumBps=5), trade(ends=1000), agent_typed("AgentStop", {"account": CORE, "key": "*", "nonce": 1}),
    e7.typed_data("WithdrawIntent", 43113, CORE, {"account": CORE, "amount": "1", "nonce": "1", "deadline": "9"}), {}, None,
], ids=["size", "pair", "dollar size", "chain", "summary", "premium", "quote end", "stop", "withdrawal", "empty", "none"])
def test_refuses_anything_else(desk, td):
    with pytest.raises(RefusedToSign):
        desk.sign(td)


def test_a_withdrawal_key_signs_the_accounts_own_withdrawal_only(desk):
    desk._put_limits({**desk.limits(), "kind": "withdraw"})
    ask = {"account": desk.limits()["account"], "amount": "1", "nonce": "1", "deadline": str(int(NOW) + 7200)}

    def sign(**edit):
        return desk.sign(e7.typed_data("WithdrawIntent", 43113, CORE, {**ask, **edit}))

    sign()
    sign(amount="1000000000")
    for edit in ({"account": CORE}, {"deadline": str(int(NOW) + 8000)}, {"amount": "600000000"}):
        with pytest.raises(RefusedToSign):
            sign(**edit)
    with pytest.raises(RefusedToSign):
        desk.sign(trade())


def test_the_limits_end_at_their_expiry_and_at_a_stop(desk):
    desk.t += 7 * 86_400
    with pytest.raises(RefusedToSign, match="limits ended"):
        desk.sign(trade(at=7 * 86_400))
    desk.t = NOW
    desk.http.live = False
    with pytest.raises(RefusedToSign, match="not the live ones"):
        desk.sign(trade())
    desk.http.live = True
    desk._put_limits = lambda limits: (_ for _ in ()).throw(OSError())  # a full disk: the stop still reaches CRX
    desk.stop()
    assert desk.http.calls[-1][0] == "stop"
    del desk._put_limits
    desk.stop()
    with pytest.raises(RefusedToSign, match="ended"):
        desk.sign(trade())


def test_the_agent_gets_no_key_no_login_and_no_free_text_signature(desk):
    def call(name, **args):
        return answer(desk, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]

    login = dict(desk.http.calls)["connect"]["signature"]
    out = json.dumps([call("connect"), call("signer_limits"), call("sign", typedData=trade())])
    assert login not in out and bytes(desk.signer._account.key).hex() not in out
    for text in ("hello", "crx-agent-auth v1\nhost: evil.test"):
        assert call("ssh_sign", message=text)["isError"]
