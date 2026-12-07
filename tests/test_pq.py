"""ML-DSA-65 sign-in (WIRE v1): the NIST vectors, the other implementations' fixtures, x-crx-pq-sig on a signed
call and the key binding. With no PQ key the signed bytes stay those of auth-vector-v5 (test_auth_vectors)."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import mldsa

import crx
from crx import _http, _pq
from crx._http import rest_message
from crx.signer import recover

from .conftest import BASE, FIX, Clock, FakeSession

PQ = FIX / "pq"
SEED = hashlib.sha256(b"crx pq fixture v1").digest()  # the fixture key's seed
VEC = json.loads((FIX / "auth-vector-v5.json").read_text())
A1 = next(c for c in VEC["cases"] if c["id"] == "A1")
TAKER = json.loads((FIX / "format-vectors-v5.json").read_text())["keys"]["taker"]


def holds(pk: bytes, sig: bytes, msg: bytes, ctx: bytes) -> bool:
    try:
        mldsa.MLDSA65PublicKey.from_public_bytes(pk).verify(sig, msg, ctx)
    except Exception:  # noqa: BLE001 - InvalidSignature, or a key or signature of another length
        return False
    return True


def read_header(value: str) -> tuple[str, bytes]:
    version, kid, sig = value.split(" ")
    assert version == "v1" and kid.startswith("kid=") and sig.startswith("sig=")
    raw = base64.b64decode(sig[4:], validate=True)
    assert base64.b64encode(raw).decode() == sig[4:] and len(raw) == _pq.SIGNATURE_LEN
    return kid[4:], raw


def message_of(case: dict) -> bytes:
    """A fixture message: ``msg_hex``, else ``msg_b64`` (rust-aws-lc), else ``msg`` as UTF-8."""
    if "msg_hex" in case:
        return bytes.fromhex(case["msg_hex"])
    return base64.b64decode(case["msg_b64"]) if "msg_b64" in case else case["msg"].encode()


def key_file(tmp_path, seed: bytes = SEED):
    path = tmp_path / "pq.key"
    pem = mldsa.MLDSA65PrivateKey.from_seed_bytes(seed).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    path.touch(mode=0o600)
    path.write_bytes(pem)
    return path


def test_acvp_sigver_vectors():
    doc = json.loads((PQ / "acvp-mldsa65-sigver.json").read_text())
    results = [holds(bytes.fromhex(t["pk"]), bytes.fromhex(t["signature"]), bytes.fromhex(t["message"]),
                     bytes.fromhex(t["context"])) for t in doc["tests"]]
    assert results == [t["testPassed"] for t in doc["tests"]] and len(results) == 15


def test_every_fixture_verifies_here_and_a_signature_made_here_verifies_under_its_key(tmp_path):
    files = sorted(p for p in PQ.glob("*.json") if not p.name.startswith("acvp-"))
    assert len(files) >= 2
    key = _pq.load_pq_key(key_file(tmp_path).read_bytes())
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    for form in (base64.b64encode(der), SEED.hex().encode()):  # the TypeScript SDK's forms
        assert _pq.PqSigner(_pq.load_pq_key(form)).kid == _pq.PqSigner(key).kid
    for path in files:
        doc = json.loads(path.read_text())
        for case in doc["cases"]:
            pk, msg, ctx = base64.b64decode(case["pk_b64"]), message_of(case), case["ctx"].encode()
            assert holds(pk, base64.b64decode(case["sig_b64"]), msg, ctx), (path.name, case["purpose"])
            assert case["kid"] == _pq.kid_of(pk)
            if "seed_sha256_of" in doc:
                assert hashlib.sha256(doc["seed_sha256_of"].encode()).digest() == SEED
                assert key.public_key().public_bytes_raw() == pk
                assert holds(pk, key.sign(msg, ctx), msg, ctx)
            if case["purpose"] == "sign-in" and "login_text" in doc:
                assert msg == _pq.eip191_digest(doc["login_text"])


def test_a_pq_key_adds_x_crx_pq_sig_over_the_login_digest_and_leaves_the_rest(tmp_path):
    c = crx.Client(key=TAKER["private_key"], network="mainnet", allow_mainnet=True, base_url=BASE,
                   state_dir=tmp_path / "state", session=FakeSession(),
                   pq_key_file=key_file(tmp_path))
    c._gw._clock = Clock(int(A1["headers"]["x-crx-ts"]) / 1000)
    _http._last_stamp = int(A1["headers"]["x-crx-ts"]) - 1
    raw = A1["body"].encode()
    h = c._gw.headers(A1["method"], A1["path"], raw)
    kid, sig = read_header(h.pop("x-crx-pq-sig"))
    assert h == A1["headers"]
    pk = mldsa.MLDSA65PrivateKey.from_seed_bytes(SEED).public_key().public_bytes_raw()
    assert kid == c.pq_kid == _pq.kid_of(pk)
    msg = rest_message(A1["method"], A1["path"], h["x-crx-address"], TAKER["address"], int(h["x-crx-ts"]), raw)
    assert holds(pk, sig, _pq.eip191_digest(msg), b"crx/sign-in/v1")
    refusal = crx.errors.from_gateway(401, {"code": "pq_signature_required", "message": "x-crx-pq-sig is required"})
    assert isinstance(refusal, crx.PqSignatureRequired) and isinstance(refusal, crx.AuthError)
    assert refusal.code == "pq_signature_required"


def test_bind_pq_key_sends_both_signatures_over_the_binding_text(make_client, session, tmp_path, account):
    c = make_client(pq_key_file=key_file(tmp_path), clock=Clock(1_796_515_200.0))
    pk = mldsa.MLDSA65PrivateKey.from_seed_bytes(SEED).public_key().public_bytes_raw()
    kid = _pq.kid_of(pk)
    expires = 1_796_515_200 + 90 * 86_400
    session.routes[("POST", "/v1/pq-keys")] = [
        (201, {"kid": kid, "alg": "ML-DSA-65", "address": c.address, "chain_id": 43113, "expires_at": expires}),
        (409, {"code": "pq_key_cap", "message": "8 live keys on this address"}),
    ]
    assert c.bind_pq_key(expires)["kid"] == kid
    req = session.calls[-1]
    body = req["body"]
    text = (f"CRX PQ key binding v1\n{account.address.lower()}\n43113\n{hashlib.sha256(pk).hexdigest()}\n"
            f"{expires}")
    assert set(body) == {"address", "chain_id", "mldsa_pub", "expires_at", "wallet_sig", "mldsa_sig"}
    assert (body["address"], body["chain_id"], body["expires_at"]) == (account.address.lower(), 43113, expires)
    assert body["mldsa_pub"] == base64.urlsafe_b64encode(pk).rstrip(b"=").decode()
    assert recover(_pq.eip191_digest(text), bytes.fromhex(body["wallet_sig"][2:])) == account.address.lower()
    assert holds(pk, base64.b64decode(body["mldsa_sig"], validate=True), text.encode(), b"crx/key-binding/v1")
    sent = {h.lower() for h in req["headers"]}
    assert not {h for h in sent if h.startswith("x-crx-")} and "authorization" not in sent, sent  # body only
    with pytest.raises(crx.PqKeyRefused) as refused:
        c.bind_pq_key(expires)
    assert refused.value.gateway_code == "pq_key_cap"
    with pytest.raises(crx.ConfigError):
        c.bind_pq_key(1_796_515_200 + 367 * 86_400)


def check_seat(monkeypatch, session, tmp_path, account):
    """Point ``python -m crx.pq_check`` at the scripted gateway with the test seat, a pq.key and a refusing probe."""
    from crx import pq_check

    monkeypatch.chdir(tmp_path)
    for name, value in (("CRX_WALLET_PK", account.key.hex()), ("CRX_BASE", BASE), ("CRX_RPC", "https://rpc.test/x"),
                        ("CRX_PQ_KEY_FILE", str(key_file(tmp_path)))):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(pq_check.requests, "Session", lambda: session)
    session.routes[("POST", "/v1/pq-keys")] = (400, {"code": "pq_key_invalid", "message": "no key"})
    session.routes[("GET", "/positions")] = {"positions": []}
    return pq_check


def secrets_of(tmp_path, account) -> list[str]:
    pem = (tmp_path / "pq.key").read_bytes().decode()
    body = "".join(pem.strip().splitlines()[1:-1])
    return [account.key.hex()[2:], body[:40], body[-40:], SEED.hex()]


def test_pq_check_passes_one_verified_signed_read_and_prints_no_key_material(
        monkeypatch, session, tmp_path, account, capsys):
    pq_check = check_seat(monkeypatch, session, tmp_path, account)
    assert pq_check.main([]) == 0
    out = capsys.readouterr()
    pk = mldsa.MLDSA65PrivateKey.from_seed_bytes(SEED).public_key().public_bytes_raw()
    assert out.out.startswith("PASS ") and out.out.count("\n") == 1 and _pq.kid_of(pk) in out.out
    signed = [c for c in session.calls if c["path"] == "/positions"]
    assert len(signed) == 1 and read_header(signed[0]["headers"]["x-crx-pq-sig"])[0] == _pq.kid_of(pk)
    probe = [c for c in session.calls if c["path"] == "/v1/pq-keys"]
    assert len(probe) == 1 and probe[0]["raw"] == b"{}" and not any(h.startswith("x-crx-") for h in probe[0]["headers"])
    assert not any(s in out.out + out.err for s in secrets_of(tmp_path, account))


def _open(tmp_path):
    (tmp_path / "pq.key").chmod(0o644)


def _garbled(tmp_path):
    (tmp_path / "pq.key").write_bytes(b"not a key\n")


def _other_message(monkeypatch):
    monkeypatch.setattr(_pq.PqSigner, "header", lambda self, m, ctx: _pq.pq_header(self.kid, self.sign(b"x" * 32, ctx)))


@pytest.mark.parametrize("case, expect", [
    ("no key file set", "no post-quantum key: set CRX_PQ_KEY_FILE"),
    ("key file missing", "does not exist: make it with crx.generate_pq_key"),
    ("key file open to others", "is open to other users (mode 0644); run chmod 600"),
    ("key file holds no ML-DSA-65 key", "holds no ML-DSA-65 private key"),
    ("gateway without post-quantum sign-in", "does not serve post-quantum sign-in"),
    ("key not bound", "refused key"),
    ("part over another message", "does not verify under the key's public half"),
])
def test_pq_check_fails_each_broken_step_with_one_line_and_exit_1(
        case, expect, monkeypatch, session, tmp_path, account, capsys):
    pq_check = check_seat(monkeypatch, session, tmp_path, account)
    secrets = secrets_of(tmp_path, account)
    if case == "no key file set":
        monkeypatch.delenv("CRX_PQ_KEY_FILE")
    elif case == "key file missing":
        (tmp_path / "pq.key").unlink()
    elif case == "key file open to others":
        _open(tmp_path)
    elif case == "key file holds no ML-DSA-65 key":
        _garbled(tmp_path)
    elif case == "gateway without post-quantum sign-in":
        session.routes[("POST", "/v1/pq-keys")] = (404, {"code": "not_found", "message": "no such endpoint"})
    elif case == "key not bound":
        session.routes[("GET", "/positions")] = (401, {"code": "pq_signature_invalid", "message": "unbound kid"})
    else:
        _other_message(monkeypatch)
    assert pq_check.main([]) == 1
    out = capsys.readouterr()
    assert out.out.startswith("FAIL ") and out.out.count("\n") == 1 and expect in out.out, out.out
    assert not any(s in out.out + out.err for s in secrets)
    if case == "key file open to others":
        assert (tmp_path / "pq.key").stat().st_mode & 0o777 == 0o644  # the check changes no file


@pytest.mark.parametrize("seat_file, expect", [
    ("keys/seat.key", "{cwd}/keys/pq.key"),  # relative to the working directory
    (None, "{home}/.crx/pq.key"),
])
def test_pq_check_key_path_prints_pq_key_beside_the_seat_key_file(seat_file, expect, monkeypatch, tmp_path, capsys):
    from crx import pq_check

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CRX_WALLET_PK_FILE", raising=False)
    if seat_file:
        (tmp_path / ".env").write_text(f"CRX_WALLET_PK_FILE={seat_file}\n")
        (tmp_path / ".env").chmod(0o600)
    assert pq_check.main(["--key-path"]) == 0
    assert capsys.readouterr().out == expect.format(cwd=Path.cwd(), home=tmp_path / "home") + "\n"


@pytest.mark.parametrize("key, pq, warns", [(True, False, 1), (True, True, 0), (False, False, 0)])
def test_a_signing_client_without_a_pq_key_warns_once_at_start_with_the_guide(
        make_client, tmp_path, caplog, monkeypatch, key, pq, warns):
    monkeypatch.delenv("CRX_PQ_KEY_FILE", raising=False)
    caplog.set_level(logging.WARNING, logger="crx")
    make_client(key=key, **({"pq_key_file": key_file(tmp_path)} if pq else {}))
    hits = [r.getMessage() for r in caplog.records if "post-quantum key" in r.getMessage()]
    assert len(hits) == warns
    assert all("CRX_PQ_KEY_FILE" in m and m.endswith("docs/upgrade-post-quantum.md") for m in hits)


def test_gateway_calls_name_the_sdk_version_unless_the_callers_session_sets_a_user_agent(make_client, session):
    session.routes[("GET", "/positions")] = {"positions": []}
    c = make_client()
    c._gw.request("GET", "/positions")
    assert session.calls[-1]["headers"]["user-agent"].startswith(f"crx-python/{crx.__version__} python-requests/")
    session.headers = {"User-Agent": "desk/1"}
    c._gw.request("GET", "/positions")
    assert "user-agent" not in session.calls[-1]["headers"]
