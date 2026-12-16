"""Normalize source and destination values for review and exact readback."""

import json
import re
from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any, cast

from ghostfolio_boursedirect_sync.activity_preservation import preserved_values
from ghostfolio_boursedirect_sync.ghostfolio import (
    activity_is_active,
    identity_marker,
    parse_identity,
)


def plain(value: Any) -> Any:
    """Lossless YAML evidence; transport numbers are explicit decimal strings."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise RuntimeError("Non-finite review number")
        text = format(value, "f")
        return (text.rstrip("0").rstrip(".") if "." in text else text) if value else "0"
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


def fingerprint(value: Any) -> str:
    return sha256(json.dumps(plain(value), sort_keys=True, ensure_ascii=True,
                             allow_nan=False).encode()).hexdigest()


def instant(value: Any) -> datetime:
    if (not isinstance(value, str) or not re.search(r"(?:Z|[+-][0-9]{2}:[0-9]{2})$", value)
            or re.search(r"\.[0-9]{7,}", value)):
        raise RuntimeError("Missing timezone or unsupported timestamp precision")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(UTC)
    except ValueError:
        raise RuntimeError("Invalid review timestamp") from None


NUMBERS = ("quantity", "unitPrice", "fee")
REPLACED = ("date", "symbol", "type", "currency", *NUMBERS, "comment")


def wire_values(payload: dict[str, Any]) -> dict[str, Any]:
    """Compare the exact numeric literals requests' normal JSON serializer sends."""
    return cast(dict[str, Any], json.loads(json.dumps(plain(payload), allow_nan=False)))


def profile(row: Mapping[str, Any]) -> dict[str, Any]:
    result = row.get("assetProfile") if "assetProfile" in row else row.get("SymbolProfile")
    if not isinstance(result, dict):
        raise RuntimeError("Unsupported review profile")
    return result


def marker_of(row: Mapping[str, Any]) -> str | None:
    comment = row.get("comment")
    if not isinstance(comment, str) or not comment.startswith("BD#v"):
        return None
    parse_identity(comment, str(row.get("type")))
    return identity_marker(comment)


def replacement_comment(row: dict[str, Any], event: dict[str, Any]) -> str:
    old = row.get("comment") or ""
    recognized = marker_of(row)
    if recognized == event["event"] or recognized in event["legacy"]:
        notes = old.partition("\n\n")[2]
    elif recognized or re.search(r"(?m)^BD#", old):
        raise RuntimeError("Ambiguous or unsupported reference")
    else:
        notes = old
    comment = event["event"] + ("\n\n" + notes if notes else "")
    if (comment != comment.strip() or "\r" in comment or notes.startswith("\n")
            or len(comment.encode("utf-16-le")) // 2 > 2000):
        raise RuntimeError("Comment cannot survive canonical destination storage")
    return str(comment)


def numeric(value: Any) -> Decimal:
    if not (isinstance(value, (str, Decimal, int)) and not isinstance(value, bool)):
        raise RuntimeError("Missing original decimal evidence")
    try:
        result = Decimal(value)
    except Exception:
        raise RuntimeError("Invalid review decimal evidence") from None
    if not result.is_finite():
        raise RuntimeError("Non-finite review decimal evidence")
    return result


def effective_currency(row: Mapping[str, Any]) -> str:
    """Reuse BD index fallback; Ghostfolio 3.96 stores redundant currency as null."""
    currency = row.get("currency") or profile(row).get("currency")
    if not isinstance(currency, str) or not currency.strip():
        raise RuntimeError("Missing activity currency evidence")
    return currency


def values_of(row: dict[str, Any]) -> dict[str, Any]:
    """Stable activity-owned evidence from the pinned Order/getActivities schema.

    Account balances, profile enrichment, server timestamps and converted values
    are not activity edits. Compare profile and tag identities, not their labels.
    """
    fields = ("id", "accountId", "accountUserId", "userId", "symbolProfileId", "createdAt", "isDraft")
    result = {key: plain(row[key]) for key in fields if key in row}
    result.update({key: plain(row.get(key)) for key in REPLACED})
    asset = profile(row)
    result["assetProfile"] = {key: plain(asset[key]) for key in
                              ("id", "symbol", "dataSource", "isin", "currency") if key in asset}
    tags = row.get("tags")
    if (not isinstance(tags, list) or any(not isinstance(tag, dict)
            or not isinstance(tag.get("id"), str) or not tag["id"] for tag in tags)
            or len({tag["id"] for tag in tags}) != len(tags)):
        raise RuntimeError("Unproven update tag identities")
    result["tags"] = [{"id": tag_id} for tag_id in sorted(tag["id"] for tag in tags)]
    result["symbol"] = asset.get("symbol")
    result["currency"] = effective_currency(row)
    result["stored currency"] = row.get("stored currency", row.get("currency"))
    for key in NUMBERS:
        result[key] = plain(numeric(row.get(key)))
    result["date"] = instant(result["date"]).isoformat()
    if "createdAt" in result:
        result["createdAt"] = instant(result["createdAt"]).isoformat()
    if "preserved fields" in row:
        if not isinstance(row["preserved fields"], dict):
            raise RuntimeError("Invalid preserved review fields")
        result["preserved fields"] = row["preserved fields"]
    else:
        stable = preserved_values(row)
        known = {*fields, *REPLACED, "assetProfile", "SymbolProfile", "tags", "account"}
        extra = {key: plain(value) for key, value in stable.items() if key not in known}
        for name in ("account", "assetProfile", "SymbolProfile"):
            if name in stable and isinstance(stable[name], dict):
                nested = dict(stable[name])
                if name == "account":
                    # Normal review consent is activity-owned. Independent
                    # cash updates must not invalidate an unchanged proposal.
                    nested.pop("balance", None)
                    nested.pop("balanceInBaseCurrency", None)
                else:
                    for identity in ("id", "symbol", "dataSource", "isin", "currency"):
                        nested.pop(identity, None)
                if nested:
                    extra[name] = plain(nested)
        result["preserved fields"] = extra
    return result


def changed_fields(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    def equal(key: str) -> bool:
        if key in NUMBERS:
            return numeric(before[key]) == numeric(after[key])
        if key == "date":
            return instant(before[key]) == instant(after[key])
        return bool(before[key] == after[key])
    return sorted(key for key in REPLACED if not equal(key))


def update_payload(row: dict[str, Any], proposed: dict[str, Any]) -> dict[str, Any]:
    """Pinned UpdateOrderDto whitelist. Preserve account and tag identities."""
    if (not row.get("id") or not row.get("accountId") or not row.get("userId")
            or profile(row).get("dataSource") != "YAHOO" or not activity_is_active(row)):
        raise RuntimeError("Unproven update ownership or active profile")
    for field in NUMBERS:
        value = numeric(row.get(field))
        if value < 0:
            raise RuntimeError("Preserved number cannot survive JSON transport")
    tags = row.get("tags")
    if (not isinstance(tags, list) or any(not isinstance(tag, dict)
            or not isinstance(tag.get("id"), str) or not tag["id"] for tag in tags)
            or len({tag["id"] for tag in tags}) != len(tags)):
        raise RuntimeError("Unproven update tag identities")
    payload = {key: proposed[key] for key in REPLACED}
    payload.update(id=row["id"], accountId=row["accountId"], dataSource="YAHOO",
                   tags=[tag["id"] for tag in tags])
    for field in NUMBERS:
        number = numeric(proposed[field])
        if number < 0:
            raise RuntimeError("Proposed number cannot survive JSON transport")
        payload[field] = number
    wire_values(payload)
    return payload


def expected_row(row: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    after = deepcopy(row)
    currency_changed = effective_currency(row) != payload["currency"]
    if currency_changed and not (row.get("type") == "DIVIDEND" and marker_of(row) is None
                                 and payload["currency"] == "EUR"):
        raise RuntimeError("Changed activity currency is forbidden")
    if currency_changed:
        after["currency"] = payload["currency"]
        if "stored currency" in after:
            after["stored currency"] = payload["currency"]
    for key in REPLACED:
        if key not in ("symbol", "currency"):
            after[key] = payload[key]
    # A different security profile has unknown derived metadata until qualified.
    # Do not invent its id, currency, provider metadata or background effects.
    if profile(row)["symbol"] != payload["symbol"]:
        raise RuntimeError("Changed security profile requires preservation qualification")
    after = plain(after)
    for key in NUMBERS:
        after[key] = plain(wire_values(payload)[key])
    return values_of(dict(after))


def row_matches(row: dict[str, Any], evidence: dict[str, Any]) -> bool:
    """Compare stable pre/post evidence with exact numbers and UTC instants."""
    try:
        actual, expected = values_of(row), values_of(evidence)
        # Already-issued journals retain their original comparison contract.
        # New intents include strict additional stored-field evidence.
        if "preserved fields" not in evidence and "account" not in evidence:
            actual.pop("preserved fields", None)
            expected.pop("preserved fields", None)
        return bool(actual == expected)
    except (RuntimeError, KeyError):
        return False
