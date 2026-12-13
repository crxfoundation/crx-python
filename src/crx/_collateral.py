"""Collateral v1. Only the development gateway can serve these RFQs."""
from __future__ import annotations

import re
from typing import Any

from eth_utils import keccak

from .errors import BadAnswer, BadRequest, RefusedToSign

UNSET = object()
TOKENS = ("BUIDL-AVAX", "BENJI-AVAX")
FIELDS = ("collateral", "canonical_rfq_id", "policy_version")


def choice(value: Any) -> str | None:
    if value is UNSET:
        return None
    if type(value) is not str or value not in TOKENS:
        raise BadRequest("Unknown collateral ID", details={"field": "collateral"})
    return value


def context(row: dict, enabled: bool) -> dict:
    if not any(k in row for k in (*FIELDS, "leg_anchor")):
        return {}
    rid = row.get("canonical_rfq_id")
    if (not enabled or row.get("collateral") not in TOKENS or row.get("policy_version") != "1"
            or not isinstance(rid, str) or not re.fullmatch("0x[0-9a-f]{64}", rid)):
        raise BadAnswer("Invalid collateral context")
    return {key: row[key] for key in FIELDS}


def echo(row: dict, expected: dict) -> None:
    if context(row, "collateral" in expected) != {k: expected[k] for k in FIELDS if k in expected}:
        raise BadAnswer("The collateral terms changed")


def leg(row: dict, chain: str, role: str, seat: str, pair: str, anchor: str, expiry: int) -> str:
    terms = context(row, True)
    chain = chain.lower()
    if chain in ("fuji", "sandbox"):
        chain = "avax-fuji"
    compact = pair.replace("/", "").upper()
    if (not terms or role not in ("maker", "taker") or not re.fullmatch("0x[0-9a-f]{40}", seat.lower())
            or not re.fullmatch("[A-Z0-9]{6}", compact) or not re.fullmatch("[a-z0-9-]+", chain)
            or not isinstance(anchor, str) or not re.fullmatch("0x[0-9a-f]{48}", anchor)
            or type(expiry) is not int or not 0 < expiry < 2**64):
        raise BadAnswer("Invalid collateral leg")
    fields = ("CRX/collateral/v1", chain, terms["canonical_rfq_id"], role, seat.lower(),
              compact, terms["collateral"], terms["policy_version"])
    parts = [part.encode() for part in fields] + [bytes.fromhex(anchor[2:])]
    digest = keccak(b"".join(len(p).to_bytes(4, "big") + p for p in parts))
    return "0x" + (digest[:24] + expiry.to_bytes(8, "big")).hex()


def check_template(rfq: dict, template: Any, chain: str, seat: str) -> None:
    if not isinstance(template, dict):
        raise BadAnswer("Missing collateral template")
    echo(template, rfq)
    bound = leg(rfq, chain, "taker", seat, rfq["pair"], template.get("leg_anchor"), rfq["quote_expiry_max"])
    try:
        served = template["typed_data"]["message"]["ownLegId"]
    except (KeyError, TypeError):
        raise BadAnswer("Missing collateral leg") from None
    if served != bound or rfq["leg_id"] != bound:
        raise BadAnswer("The collateral leg differs from the request")


def refuse_execution(*rows: dict) -> None:
    if any(any(key in row for key in (*FIELDS, "leg_anchor")) for row in rows if isinstance(row, dict)):
        raise RefusedToSign("Collateral execution is unavailable")
