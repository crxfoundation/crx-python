"""Propose a change to a Safe: CRX builds the Safe transaction, the Safe Transaction Service queues it, and each
owner signs it in the Safe app.

``SafeProposer.propose()`` asks the CRX decisions API for the review of a change, checks the EIP-712 SafeTx hash of
the Safe transaction it sends, records the proposal at CRX and queues it in the Safe Transaction Service of the
Safe's chain. The key that proposes is a delegate of the Safe: the service counts an owner's proposal signature as
that owner's approval, and keeps an unsigned proposal out of its queue lists. The SDK never posts an approval.
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests
from eth_abi import encode
from eth_account.signers.local import LocalAccount
from eth_utils import keccak, to_checksum_address

from . import _eip712 as e7
from ._http import debug_hooks, host_of, user_agent
from ._keys import load_account
from .errors import (
    AlreadyWaiting, AuthError, BadAnswer, BadRequest, ChainNotServed, ChangeNotNow, ConfigError, CrxError,
    HashMismatch, NetworkError, NotDelegate, OwnerKeyRefused, RateLimited, RefusedToSign, SafeChanged,
    SafeNotIndexed, ServerError, ServiceRefused, ServiceUnavailable, clean, first_line, retry_after_secs,
)
from .signer import LocalSigner, recover

DEFAULT_URL = "https://discover.crxfx.com"
DECISIONS_PATH = "/api/discover/multisig/decisions"
ENV_AGENT_KEY = "CRX_AGENT_KEY"
TX_SERVICE = "https://api.safe.global/tx-service/"
SAFE_APP = "https://app.safe.global"
# Chain id -> the short name of its Safe Transaction Service and of the Safe app. Fuji (43113) has none.
SHORT_NAMES = {1: "eth", 11155111: "sep", 84532: "basesep", 43114: "avax"}
SAFE_KEYS = ("committee", "emergency", "steward")
ZERO = "0x" + "00" * 20
U256 = 2**256
TOTP_STEP = 3600  # seconds: the Safe Transaction Service delegate signature counter

TX_FIELDS = ("to", "value", "data", "operation", "safeTxGas", "baseGas", "gasPrice", "gasToken", "refundReceiver",
             "nonce")
_TX_DEFAULTS = {"value": 0, "data": "0x", "operation": 0, "safeTxGas": 0, "baseGas": 0, "gasPrice": 0,
                "gasToken": ZERO, "refundReceiver": ZERO}
_SAFE_TX_TYPES = [
    {"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}, {"name": "data", "type": "bytes"},
    {"name": "operation", "type": "uint8"}, {"name": "safeTxGas", "type": "uint256"},
    {"name": "baseGas", "type": "uint256"}, {"name": "gasPrice", "type": "uint256"},
    {"name": "gasToken", "type": "address"}, {"name": "refundReceiver", "type": "address"},
    {"name": "nonce", "type": "uint256"},
]
SAFE_TX_TYPEHASH = keccak(text="SafeTx(address to,uint256 value,bytes data,uint8 operation,uint256 safeTxGas,"
                               "uint256 baseGas,uint256 gasPrice,address gasToken,address refundReceiver,uint256 nonce)")
SAFE_DOMAIN_TYPEHASH = keccak(text="EIP712Domain(uint256 chainId,address verifyingContract)")
DELEGATE_TYPEHASH = keccak(text="Delegate(address delegateAddress,uint256 totp)")
DELEGATE_DOMAIN_TYPEHASH = keccak(text="EIP712Domain(string name,string version,uint256 chainId)")

_AGENT_KEY = re.compile(r"crxca_[0-9a-f]{16}_[A-Za-z0-9_-]{43}")
_HASH = re.compile(r"0x[0-9a-fA-F]{64}")
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}")
_HEX = re.compile(r"0x(?:[0-9a-fA-F]{2})*")
_DECIMAL = re.compile(r"[0-9]{1,78}")

# The decisions API's 409 texts (every-action-spec, Outcomes) and the error each one raises.
_DECISIONS_409 = {
    "This change does not apply now.": ChangeNotNow,
    "Safe details changed. Refresh and review again.": SafeChanged,
    "This change already waits for signatures.": AlreadyWaiting,
}
OWNER_KEY = ("This key is an owner of the Safe: its proposal would count as its approval. Add a delegate with "
             "add_delegate() and propose with the delegate key.")


@dataclass(frozen=True)
class SafeProposal:
    """One proposal. ``recorded``: CRX holds it. ``proposed``: the Safe Transaction Service queues it; the owners
    sign it at ``queue_url``. A dry run has both False."""

    safe_tx_hash: str
    safe: str
    chain_id: int
    nonce: int
    tx: dict = field(repr=False)
    proposer: str
    title: str | None = None
    plan: dict | None = field(default=None, repr=False)
    queue_url: str | None = None
    recorded: bool = False
    proposed: bool = False


def _uint(name: str, value: Any, top: int = U256) -> int:
    if isinstance(value, bool):
        raise ValueError(name)
    if isinstance(value, int):
        n = value
    elif isinstance(value, str) and _DECIMAL.fullmatch(value):
        n = int(value)
    else:
        raise ValueError(name)
    if not 0 <= n < top:
        raise ValueError(name)
    return n


def _addr(name: str, value: Any) -> str:
    if not isinstance(value, str) or not _ADDR.fullmatch(value):
        raise ValueError(name)
    return to_checksum_address(value)


def safe_tx_of(tx: Any, *, defaults: bool = False) -> dict:
    """Return the Safe transaction ``tx`` with checked fields: addresses checksummed, ``data`` lower-case 0x hex,
    numbers as ints. ``defaults`` fills each field but ``to`` and ``nonce``: no value, no data, a call, no refund.

    Raises:
        ValueError: a field is missing or out of range; the message names it.
    """
    if not isinstance(tx, dict):
        raise ValueError("tx")
    src = {**_TX_DEFAULTS, **tx} if defaults else tx
    missing = [k for k in TX_FIELDS if k not in src]
    if missing:
        raise ValueError(missing[0])
    data = src["data"]
    if data is None and defaults:
        data = "0x"
    if not isinstance(data, str) or not _HEX.fullmatch(data):
        raise ValueError("data")
    return {
        "to": _addr("to", src["to"]),
        "value": _uint("value", src["value"]),
        "data": data.lower(),
        "operation": _uint("operation", src["operation"], 2),
        "safeTxGas": _uint("safeTxGas", src["safeTxGas"]),
        "baseGas": _uint("baseGas", src["baseGas"]),
        "gasPrice": _uint("gasPrice", src["gasPrice"]),
        "gasToken": _addr("gasToken", src["gasToken"]),
        "refundReceiver": _addr("refundReceiver", src["refundReceiver"]),
        "nonce": _uint("nonce", src["nonce"]),
    }


def safe_tx_hash(safe: str, chain_id: int, tx: dict) -> str:
    """Return the EIP-712 SafeTx hash of ``tx`` (as ``safe_tx_of`` returns it) at ``safe`` on ``chain_id``: the
    hash each owner signs, and the Safe's own ``getTransactionHash`` (Safe 1.3.0 and later)."""
    sep = keccak(encode(["bytes32", "uint256", "address"], [SAFE_DOMAIN_TYPEHASH, chain_id, safe]))
    body = keccak(encode(
        ["bytes32", "address", "uint256", "bytes32", "uint8", "uint256", "uint256", "uint256", "address", "address",
         "uint256"],
        [SAFE_TX_TYPEHASH, tx["to"], tx["value"], keccak(bytes.fromhex(tx["data"][2:])), tx["operation"],
         tx["safeTxGas"], tx["baseGas"], tx["gasPrice"], tx["gasToken"], tx["refundReceiver"], tx["nonce"]]))
    return "0x" + keccak(b"\x19\x01" + sep + body).hex()


def _safe_tx_typed(safe: str, chain_id: int, tx: dict) -> dict:
    return {
        "types": {"EIP712Domain": [{"name": "chainId", "type": "uint256"},
                                   {"name": "verifyingContract", "type": "address"}],
                  "SafeTx": copy.deepcopy(_SAFE_TX_TYPES)},
        "primaryType": "SafeTx",
        "domain": {"chainId": chain_id, "verifyingContract": safe},
        "message": dict(tx),
    }


def _delegate_typed(chain_id: int, delegate: str, totp: int) -> tuple[dict, bytes]:
    td = {
        "types": {"EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                                   {"name": "chainId", "type": "uint256"}],
                  "Delegate": [{"name": "delegateAddress", "type": "address"}, {"name": "totp", "type": "uint256"}]},
        "primaryType": "Delegate",
        "domain": {"name": "Safe Transaction Service", "version": "1.0", "chainId": chain_id},
        "message": {"delegateAddress": delegate, "totp": totp},
    }
    sep = keccak(encode(["bytes32", "bytes32", "bytes32", "uint256"],
                        [DELEGATE_DOMAIN_TYPEHASH, keccak(text="Safe Transaction Service"), keccak(text="1.0"),
                         chain_id]))
    body = keccak(encode(["bytes32", "address", "uint256"], [DELEGATE_TYPEHASH, delegate, totp]))
    return td, keccak(b"\x19\x01" + sep + body)


def _base_url(url: Any, what: str) -> str:
    if not isinstance(url, str):
        raise ConfigError(f"{what} must be an https URL")
    u = urlsplit(url)
    local = u.hostname in ("localhost", "127.0.0.1", "::1")
    if u.scheme != "https" and not (u.scheme == "http" and local):
        raise ConfigError(f"{what} must be an https URL (http only for localhost)")
    if u.username or u.password or u.query or u.fragment:
        raise ConfigError(f"{what} must carry no credentials, query or fragment")
    return url.rstrip("/")


def _body(r: requests.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return None


def _service_text(body: Any, text: str) -> str:
    """The reasons of a Safe Transaction Service refusal, on one line: field errors as ``field: reason``."""
    parts: list[str] = []

    def walk(value: Any, where: str) -> None:
        if isinstance(value, str):
            parts.append(f"{where}: {value}" if where and where not in ("nonFieldErrors", "detail", "message")
                         else value)
        elif isinstance(value, list):
            for v in value:
                walk(v, where)
        elif isinstance(value, dict):
            for k, v in value.items():
                if k not in ("code", "arguments"):
                    walk(v, str(k))

    walk(body, "")
    return clean("; ".join(parts) if parts else first_line(text or ""), 300)


class SafeProposer:
    """Propose changes to a Safe with a delegate key; the owners sign them in the Safe app.

    Args:
        agent_key: The CRX agent key (``crxca_<id>_<secret>``) of a committee Safe owner, scope ``decisions``.
            Default: ``CRX_AGENT_KEY``. Only ``propose()`` and ``propose_recorded()`` need it.
        key, key_file, account: The proposing key: a delegate of the Safe for ``propose()`` and ``propose_tx()``;
            an owner of the Safe for ``add_delegate()``. ``account`` takes a signer object in place of a key: an
            ``address`` and ``sign_typed_data(dict)`` or ``sign_hash(bytes)``. Never read from ``CRX_WALLET_PK``.
        url: The CRX decisions host.
        tx_service_url: A Safe Transaction Service to use for every chain, in place of the public ones.
        tx_service_api_key: A Safe API key, sent to the Safe Transaction Service only.
    """

    def __init__(
        self,
        agent_key: str | None = None,
        *,
        key: str | bytes | None = None,
        key_file: str | Path | None = None,
        account: Any = None,
        url: str = DEFAULT_URL,
        tx_service_url: str | None = None,
        tx_service_api_key: str | None = None,
        session: requests.Session | None = None,
        timeout: float = 20.0,
        env: Callable[[str], str | None] | None = None,
    ) -> None:
        getenv = env if env is not None else os.environ.get
        self._signer: Any = None
        self.__agent_key: str | None = None
        self.__service_key: str | None = None
        if agent_key is None:
            agent_key = getenv(ENV_AGENT_KEY) or None
        if agent_key is not None:
            agent_key = agent_key.strip() if isinstance(agent_key, str) else agent_key
            if not isinstance(agent_key, str) or not _AGENT_KEY.fullmatch(agent_key):
                agent_key = None
                raise ConfigError("the agent key is not valid: it reads crxca_<id>_<secret>")
        self.__agent_key = agent_key
        agent_key = None
        if tx_service_api_key is not None and (not isinstance(tx_service_api_key, str) or not tx_service_api_key
                                               or any(c.isspace() for c in tx_service_api_key)):
            tx_service_api_key = None
            raise ConfigError("tx_service_api_key must be one token with no spaces")
        self.__service_key = tx_service_api_key
        tx_service_api_key = None
        if account is not None:
            if key is not None or key_file is not None:
                raise ConfigError("set one of key, key_file and account")
            self._signer = _signer_of(account)
        else:
            loaded = load_account(key, key_file, lambda _name: None)
            key = None
            self._signer = None if loaded is None else LocalSigner(loaded)
        self.url = _base_url(url, "url")
        self.tx_service_url = None if tx_service_url is None else _base_url(tx_service_url, "tx_service_url")
        self._session = session if session is not None else requests.Session()
        self._timeout = timeout
        self._clock = time.time

    def __repr__(self) -> str:
        who = self.proposer or "no key"
        return f"SafeProposer({host_of(getattr(self, 'url', ''))}, proposer={who})"

    def __getstate__(self) -> Any:
        raise TypeError("a SafeProposer holds keys and cannot be pickled or copied")

    @property
    def proposer(self) -> str | None:
        """The checksummed address of the proposing key, or None."""
        return None if self._signer is None else to_checksum_address(self._signer.address)

    # ----- public calls -------------------------------------------------------------------------------------

    def propose(self, action: str, values: dict, *, safe: str = "committee", name: str | None = None,
                dry_run: bool = False) -> SafeProposal:
        """Propose the change ``action`` with ``values`` to the CRX Safe ``safe`` (committee, emergency or steward).

        Order: the review at CRX, the SafeTx hash check, the proposer check at the Safe Transaction Service, the
        record at CRX, the proposal in the service queue. ``dry_run`` stops before the record: nothing is recorded
        or proposed.

        Raises:
            HashMismatch: the Safe transaction CRX sent does not hash to its Safe transaction hash.
            OwnerKeyRefused, NotDelegate: the key cannot propose to this Safe.
            BadRequest, AuthError, ChangeNotNow, SafeChanged, AlreadyWaiting, RateLimited, ServiceUnavailable:
                CRX refused the review or the record.
            ChainNotServed, SafeNotIndexed, ServiceRefused: the Safe Transaction Service cannot take it.
        """
        if safe not in SAFE_KEYS:
            raise ConfigError("safe is committee, emergency or steward")
        if not isinstance(action, str) or not action:
            raise ConfigError("action names one change, as in actions.json")
        if not isinstance(values, dict):
            raise ConfigError("values is a dict of the change's inputs")
        if name is not None and not isinstance(name, str):
            raise ConfigError("name is a string")
        self._need_signer()
        body: dict[str, Any] = {"action": action, "values": values, "safe": safe}
        if name is not None:
            body["name"] = name
        review = self._decisions("POST", body, ok=(200,))
        item = self._reviewed(review)
        base = self._service(item["chainId"])
        self._check_proposer(base, item["safe"])
        if dry_run:
            return self._result(item, review, recorded=False, proposed=False)
        rec = self._decisions("POST", {**body, "review": review["review"], "create": True}, ok=(200, 201))
        got = rec.get("safeTxHash")
        if not isinstance(got, str) or got.lower() != item["safeTxHash"]:
            raise BadAnswer("CRX recorded another Safe transaction hash; nothing was proposed",
                            details={"safe_tx_hash": item["safeTxHash"]})
        self._post_proposal(base, item, self._origin(), recorded=True)
        return self._result(item, review, recorded=True, proposed=True)

    def propose_recorded(self, safe_tx_hash: str) -> SafeProposal:
        """Queue a proposal CRX holds in the Safe Transaction Service again, from its hash: after a ``propose()``
        that recorded it and then lost the service. The service keeps one copy of each hash."""
        if not isinstance(safe_tx_hash, str) or not _HASH.fullmatch(safe_tx_hash):
            raise ConfigError("safe_tx_hash is 0x and 64 hex characters")
        self._need_signer()
        entry = self._decisions("GET", None, ok=(200,), query=f"?proposal={safe_tx_hash.lower()}")
        item = self._reviewed(entry, review_needed=False)
        if item["safeTxHash"] != safe_tx_hash.lower():
            raise BadAnswer("CRX sent another proposal than the one asked; nothing was proposed")
        base = self._service(item["chainId"])
        self._check_proposer(base, item["safe"])
        self._post_proposal(base, item, self._origin(), recorded=True)
        return self._result(item, entry, recorded=True, proposed=True)

    def propose_tx(self, safe: str, chain_id: int, tx: dict, *, origin: str | None = None) -> SafeProposal:
        """Queue the Safe transaction ``tx`` for ``safe`` on ``chain_id`` in the Safe Transaction Service. ``tx``
        uses the Safe field names; ``to`` and ``nonce`` are needed, the rest defaults to no value, no data, a call
        and no refund."""
        self._need_signer()
        try:
            safe = _addr("safe", safe)
            chain_id = _uint("chain_id", chain_id)
            norm = safe_tx_of(tx, defaults=True)
        except ValueError as e:
            raise ConfigError(f"the Safe transaction is not valid: check {e}") from None
        if origin is not None and (not isinstance(origin, str) or len(origin) > 200):
            raise ConfigError("origin is a string of at most 200 characters")
        item = {"safe": safe, "chainId": chain_id, "tx": norm, "safeTxHash": safe_tx_hash(safe, chain_id, norm)}
        base = self._service(chain_id)
        self._check_proposer(base, safe)
        self._post_proposal(base, item, origin, recorded=False)
        return self._result(item, {}, recorded=False, proposed=True)

    def add_delegate(self, safe: str, chain_id: int, delegate: str, *, label: str = "CRX proposer") -> None:
        """Add ``delegate`` as a proposer of ``safe``, signed by this key, an owner of the Safe. Off-chain, once
        per delegate. The delegate proposes; it never approves."""
        self._need_signer()
        try:
            safe, delegate = _addr("safe", safe), _addr("delegate", delegate)
            chain_id = _uint("chain_id", chain_id)
        except ValueError as e:
            raise ConfigError(f"{e} is not valid") from None
        if not isinstance(label, str) or not 1 <= len(label) <= 50:
            raise ConfigError("label is 1 to 50 characters")
        base = self._service(chain_id)
        owners = self._owners(base, safe)
        if delegate in owners:
            raise ConfigError("the delegate is an owner of the Safe: its proposals would count as approvals")
        body = {"safe": safe, "delegate": delegate, "delegator": self.proposer,
                "signature": self._sign_delegate(chain_id, delegate), "label": label}
        self._service_call("POST", base + "/api/v2/delegates/", body, ok=(200, 201, 202, 204))

    def remove_delegate(self, safe: str, chain_id: int, delegate: str, *, delegator: str | None = None) -> bool:
        """Remove ``delegate`` from ``safe``, signed by this key: the owner that added it (the default
        ``delegator``) or the delegate itself. True when removed, False when the service holds no such delegate."""
        self._need_signer()
        try:
            safe, delegate = _addr("safe", safe), _addr("delegate", delegate)
            chain_id = _uint("chain_id", chain_id)
            delegator = self.proposer if delegator is None else _addr("delegator", delegator)
        except ValueError as e:
            raise ConfigError(f"{e} is not valid") from None
        base = self._service(chain_id)
        body = {"safe": safe, "delegator": delegator, "signature": self._sign_delegate(chain_id, delegate)}
        r = self._service_call("DELETE", base + f"/api/v2/delegates/{delegate}/", body, ok=(204, 404))
        return r.status_code == 204

    def queue_url(self, safe: str, chain_id: int, safe_tx_hash: str) -> str | None:
        """The Safe app page of one proposal, or None for a chain the Safe app does not name."""
        short = SHORT_NAMES.get(chain_id)
        if short is None:
            return None
        safe = to_checksum_address(safe)
        return f"{SAFE_APP}/transactions/tx?safe={short}:{safe}&id=multisig_{safe}_{safe_tx_hash}"

    # ----- steps --------------------------------------------------------------------------------------------

    def _need_signer(self) -> None:
        if self._signer is None:
            raise ConfigError("this call needs the proposing key: pass key=, key_file= or account=")

    def _origin(self) -> str:
        return json.dumps({"name": "CRX", "url": self.url}, separators=(",", ":"))

    def _service(self, chain_id: int) -> str:
        if self.tx_service_url is not None:
            return self.tx_service_url
        short = SHORT_NAMES.get(chain_id)
        if short is None:
            raise ChainNotServed(f"no Safe Transaction Service serves chain {chain_id}; nothing was sent. Served: "
                                 + ", ".join(str(c) for c in SHORT_NAMES) + ". Pass tx_service_url= for an own one.")
        return TX_SERVICE + short

    def _reviewed(self, answer: dict, review_needed: bool = True) -> dict:
        """The Safe transaction of a review (or of a recorded proposal), after the SafeTx hash check."""
        try:
            safe = _addr("safe", answer.get("safe"))
            chain_id = _uint("chainId", answer.get("chainId"))
            tx = safe_tx_of(answer.get("tx"))
            sent = answer.get("safeTxHash")
            if not isinstance(sent, str) or not _HASH.fullmatch(sent):
                raise ValueError("safeTxHash")
            shown = _uint("nonce", answer["nonce"]) if "nonce" in answer else tx["nonce"]
            if review_needed and not isinstance(answer.get("review"), str):
                raise ValueError("review")
        except ValueError as e:
            raise BadAnswer(f"CRX sent a review this SDK cannot read ({e}); nothing was recorded. Update the SDK.")
        own = safe_tx_hash(safe, chain_id, tx)
        if own != sent.lower():
            raise HashMismatch(f"the Safe transaction hashes to {own}, not to the {sent.lower()} CRX sent; nothing "
                               "was recorded or proposed", details={"safe_tx_hash": sent.lower(), "computed": own})
        if shown != tx["nonce"]:
            raise HashMismatch(f"CRX shows nonce {shown} but the Safe transaction carries nonce {tx['nonce']}; nothing "
                               "was recorded or proposed", details={"safe_tx_hash": own})
        return {"safe": safe, "chainId": chain_id, "tx": tx, "safeTxHash": own}

    def _owners(self, base: str, safe: str) -> list[str]:
        r = self._service_call("GET", base + f"/api/v1/safes/{safe}/", None, ok=(200,))
        owners = (_body(r) or {}).get("owners")
        if not isinstance(owners, list) or not all(isinstance(o, str) and _ADDR.fullmatch(o) for o in owners):
            raise BadAnswer(f"{host_of(base)} sent no owner list for the Safe")
        return [to_checksum_address(o) for o in owners]

    def _check_proposer(self, base: str, safe: str) -> None:
        """Refuse an owner key, and a key that is no delegate of the Safe, before anything is recorded."""
        me = self.proposer
        owners = self._owners(base, safe)
        if me in owners:
            raise OwnerKeyRefused(OWNER_KEY)
        r = self._service_call("GET", base + f"/api/v2/delegates/?delegate={me}", None, ok=(200,))
        rows = (_body(r) or {}).get("results")
        now = datetime.fromtimestamp(self._clock(), timezone.utc)
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or str(row.get("delegate", "")).lower() != me.lower():
                continue
            if row.get("safe") is not None and str(row.get("safe")).lower() != safe.lower():
                continue
            if str(row.get("delegator", "")).lower() not in {o.lower() for o in owners}:
                continue
            if _expired(row.get("expiryDate"), now):
                continue
            return
        raise NotDelegate(f"the key {me} is no delegate of the Safe {safe}; nothing was proposed. An owner adds it "
                          "with add_delegate().")

    def _post_proposal(self, base: str, item: dict, origin: str | None, *, recorded: bool) -> None:
        tx, safe = item["tx"], item["safe"]
        digest = bytes.fromhex(item["safeTxHash"][2:])
        sig = self._sign(_safe_tx_typed(safe, item["chainId"], tx), digest)
        body = {
            "to": tx["to"], "value": str(tx["value"]), "data": tx["data"], "operation": tx["operation"],
            "safeTxGas": str(tx["safeTxGas"]), "baseGas": str(tx["baseGas"]), "gasPrice": str(tx["gasPrice"]),
            "gasToken": tx["gasToken"], "refundReceiver": tx["refundReceiver"], "nonce": str(tx["nonce"]),
            "contractTransactionHash": item["safeTxHash"], "sender": self.proposer, "signature": sig,
            "origin": origin,
        }
        try:
            self._service_call("POST", base + f"/api/v2/safes/{safe}/multisig-transactions/", body, ok=(200, 201))
        except CrxError as e:
            e.details.setdefault("safe_tx_hash", item["safeTxHash"])
            e.details["recorded"] = recorded
            if recorded:
                e.args = (clean(f"{e} CRX holds the proposal: queue it again with "
                                f"propose_recorded('{item['safeTxHash']}').", 500),)
            raise

    def _result(self, item: dict, answer: dict, *, recorded: bool, proposed: bool) -> SafeProposal:
        plan = answer.get("plan") if isinstance(answer.get("plan"), dict) else None
        title = plan.get("title") if plan else answer.get("title")
        tx = {k: (str(v) if isinstance(v, int) and k != "operation" else v) for k, v in item["tx"].items()}
        return SafeProposal(
            safe_tx_hash=item["safeTxHash"], safe=item["safe"], chain_id=item["chainId"], nonce=item["tx"]["nonce"],
            tx=tx, proposer=self.proposer, title=clean(title, 200) if isinstance(title, str) else None, plan=plan,
            queue_url=self.queue_url(item["safe"], item["chainId"], item["safeTxHash"]),
            recorded=recorded, proposed=proposed)

    # ----- signing ------------------------------------------------------------------------------------------

    def _sign(self, td: dict, digest: bytes) -> str:
        """Sign ``td`` (whose digest is ``digest``) and return 0x hex; RefusedToSign unless it recovers to the key."""
        signer = self._signer
        why = None
        try:
            if callable(getattr(signer, "sign_typed_data", None)):
                raw = signer.sign_typed_data(copy.deepcopy(td))
            else:
                raw = signer.sign_hash(digest)
            sig = e7.normalize_sig(raw)
            who = recover(digest, sig)
        except Exception as e:  # noqa: BLE001 - the signer's own failure: nothing was sent
            why = type(e).__name__
        if why is not None:
            raise RefusedToSign(f"the key gave no usable signature ({why}); nothing was sent")
        if who != self.proposer.lower():
            raise RefusedToSign("the signature does not recover to the key; nothing was sent")
        return e7.h0x(sig)

    def _sign_delegate(self, chain_id: int, delegate: str) -> str:
        td, digest = _delegate_typed(chain_id, delegate, int(self._clock()) // TOTP_STEP)
        return self._sign(td, digest)

    # ----- HTTP ---------------------------------------------------------------------------------------------

    def _send(self, method: str, url: str, body: Any, headers: dict[str, str]) -> requests.Response:
        h = {"accept": "application/json", **headers}
        raw = None
        if body is not None:
            try:
                raw = json.dumps(body, separators=(",", ":")).encode()
            except (TypeError, ValueError):
                raise ConfigError("values must be JSON: strings, numbers, lists and dicts") from None
            h["content-type"] = "application/json"
        if (getattr(self._session, "headers", None) or {}).get("User-Agent") in (None, requests.utils.default_user_agent()):
            h["user-agent"] = user_agent()
        failed = None
        try:
            r = self._session.request(method, url, headers=h, data=raw, timeout=self._timeout, allow_redirects=False,
                                      **debug_hooks(self._session))
        except requests.RequestException as e:
            failed = type(e).__name__
        else:
            return r
        raise NetworkError(f"{host_of(url)} did not answer ({failed})")

    def _decisions(self, method: str, body: Any, *, ok: tuple[int, ...], query: str = "") -> dict:
        if self.__agent_key is None:
            raise ConfigError("this call needs the agent key: pass agent_key= or set CRX_AGENT_KEY")
        r = self._send(method, self.url + DECISIONS_PATH + query, body,
                       {"authorization": f"Bearer {self.__agent_key}"})
        out = _body(r)
        if r.status_code not in ok:
            raise _decisions_error(r, out, host_of(self.url))
        if not isinstance(out, dict):
            raise BadAnswer(f"{host_of(self.url)} sent an answer that is not a JSON object", status=r.status_code)
        return out

    def _service_call(self, method: str, url: str, body: Any, *, ok: tuple[int, ...]) -> requests.Response:
        headers = {} if self.__service_key is None else {"authorization": f"Bearer {self.__service_key}"}
        r = self._send(method, url, body, headers)
        if r.status_code not in ok:
            raise _service_error(r, host_of(url), method)
        return r


def _signer_of(account: Any) -> Any:
    if isinstance(account, LocalAccount):
        return LocalSigner(account)
    try:
        e7.address(getattr(account, "address", None))
    except ValueError:
        raise ConfigError("account has no 0x address") from None
    if not (callable(getattr(account, "sign_typed_data", None)) or callable(getattr(account, "sign_hash", None))):
        raise ConfigError("account needs sign_typed_data or sign_hash")
    return account


def _expired(value: Any, now: datetime) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at <= now


def _decisions_error(r: requests.Response, body: Any, host: str) -> CrxError:
    """The typed error of a decisions API refusal (every-action-spec Outcomes; agent key refusals)."""
    status = r.status_code
    said = body.get("error") if isinstance(body, dict) else None
    code = body.get("code") if isinstance(body, dict) else None
    msg = clean(said, 300) if isinstance(said, str) and said.strip() else f"HTTP {status} from {host}"
    kw: dict[str, Any] = {"status": status, "gateway_code": clean(code, 64) if isinstance(code, str) else None}
    if status == 409 and said in _DECISIONS_409:
        return _DECISIONS_409[said](msg, **kw)
    if status in (400, 415):
        return BadRequest(msg, **kw)
    if status == 401:
        return AuthError(msg, **kw)
    if status == 404:
        return ConfigError(f"{host} takes no agent key or holds no such proposal (HTTP 404); use the host CRX "
                           "named with the key", **kw)
    if status == 429:
        e = RateLimited(msg, details=_wait(r), **kw)
        e.retry_after = e.details.get("retry_after_secs")
        return e
    if status == 503:
        return ServiceUnavailable(msg, **kw)
    if status >= 500:
        return ServerError(msg, **kw)
    return CrxError(msg, code=f"http_{status}", **kw)


def _service_error(r: requests.Response, host: str, method: str) -> CrxError:
    """The typed error of a Safe Transaction Service refusal."""
    status = r.status_code
    text = _service_text(_body(r), getattr(r, "text", "") or "")
    msg = f"{host}: {text}" if text else f"HTTP {status} from {host}"
    kw: dict[str, Any] = {"status": status}
    if status == 429:
        e = RateLimited(msg, details=_wait(r), **kw)
        e.retry_after = e.details.get("retry_after_secs")
        return e
    if status >= 500:
        return ServerError(msg, **kw)
    if "is not an owner or delegate" in text:
        return NotDelegate(msg, **kw)
    if "still not indexed" in text or (status == 404 and method == "GET"):
        return SafeNotIndexed(f"{host} does not know the Safe yet; retry in a few minutes", **kw)
    return ServiceRefused(msg, **kw)


def _wait(r: requests.Response) -> dict:
    secs = retry_after_secs((getattr(r, "headers", None) or {}).get("Retry-After"))
    return {} if secs is None else {"retry_after_secs": secs}


__all__ = ["SafeProposer", "SafeProposal", "safe_tx_hash", "safe_tx_of", "SHORT_NAMES"]
