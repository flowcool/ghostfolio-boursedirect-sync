"""Persistent one-to-one activity review. No migration or deletion executor.

The operator edits approvals between runs. Locks coordinate runtime writers;
byte checks detect observed edits, not arbitrary-editor compare-and-swap.
"""

import fcntl
import json
import logging
import os
import re
import stat
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any, TypedDict, cast
from uuid import uuid4

import yaml

from ghostfolio_boursedirect_sync import activity_reconciliation as reconciliation_rules
from ghostfolio_boursedirect_sync import ghostfolio
from ghostfolio_boursedirect_sync.activity_preservation import preserved_values
from ghostfolio_boursedirect_sync.ghostfolio import (
    activity_is_active,
    identity_marker,
    parse_identity,
)
from ghostfolio_boursedirect_sync.models import Activity, ReviewResult, Settings
from ghostfolio_boursedirect_sync.sync import legacy_notice_identity

log = logging.getLogger(__name__)


class ReviewState(TypedDict):
    path: Path
    journal_path: Path
    inputs: list[Path]
    lock: int
    original: bytes | None
    journal_original: bytes | None
    document: dict[str, Any]
    journal: dict[str, Any]
    state_path: Path
    state_original: bytes | None
    evidence: dict[str, Any]


def read_yaml(data: bytes) -> dict[str, Any]:
    """YAML with duplicate rejection and only true/false boolean tokens.

    Compose scalar nodes directly: this avoids global SafeLoader mutations and
    preserves literal yes without interpreting true as operator authority.
    """
    def value(node: yaml.Node, approval: bool = False) -> Any:
        if isinstance(node, yaml.MappingNode):
            result: dict[str, Any] = {}
            for key_node, item in node.value:
                if not isinstance(key_node, yaml.ScalarNode):
                    raise RuntimeError("Review YAML keys must be strings")
                key = key_node.value
                if key in result:
                    raise RuntimeError("Duplicate review YAML key")
                result[key] = value(item, key in ("approve", "decision"))
            return result
        if isinstance(node, yaml.SequenceNode):
            return [value(item) for item in node.value]
        if not isinstance(node, yaml.ScalarNode):
            raise RuntimeError("Invalid review YAML node")
        if node.tag.endswith(":null"):
            return None
        if node.tag.endswith(":bool"):
            return {"true": True, "false": False}.get(node.value, node.value)
        if node.tag.endswith(":int"):
            if not re.fullmatch(r"[0-9]+", node.value):
                if approval:
                    return node.value
                raise RuntimeError("Unsupported review integer")
            return int(node.value)
        if not node.tag.endswith(":str"):
            if approval and node.tag.endswith((":float", ":timestamp")):
                return node.value
            raise RuntimeError("Review numbers must use quoted plain-decimal text")
        return node.value

    try:
        root = yaml.compose(data, Loader=yaml.SafeLoader)
        result = value(root) if root is not None else None
    except (yaml.YAMLError, RecursionError, ValueError):
        raise RuntimeError("Invalid review YAML") from None
    if not isinstance(result, dict):
        raise RuntimeError("Review must be a keyed YAML document")
    return result


def safe_path(path: Path, inputs: Sequence[Path]) -> None:
    """Reject links, public permissions and any input/output inode alias."""
    if not path.is_absolute():
        path = path.absolute()
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise RuntimeError("Review paths must not contain symlinks")
    if not path.parent.is_dir():
        raise RuntimeError("Review parent directory is missing")
    parent = path.parent.stat()
    parent_mode = stat.S_IMODE(parent.st_mode)
    if parent.st_uid != os.getuid() or parent_mode & 0o700 != 0o700 or parent_mode & 0o027:
        raise RuntimeError("Review parent requires 0750 or 0700 permissions")
    if path.exists():
        info = path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o037 or info.st_nlink != 1
                or not info.st_mode & 0o400 or not info.st_mode & 0o200):
            raise RuntimeError("Review files require private readable writable regular files")
    for source in inputs:
        if (source.is_dir() and path.resolve().is_relative_to(source.resolve())) or path.resolve() == source.resolve() or (
                path.exists() and source.exists() and os.path.samefile(path, source)):
            raise RuntimeError("Review output overlaps an input")


def file_bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


def validate_document(document: dict[str, Any], collection: str) -> None:
    if (set(document) != {"version", collection} or type(document["version"]) is not int
            or document["version"] != 1 or not isinstance(document[collection], dict)):
        raise RuntimeError("Invalid review document schema")
    if any(not isinstance(key, str) or not isinstance(row, dict)
           for key, row in document[collection].items()):
        raise RuntimeError("Invalid keyed review records")


SECTIONS = ("reference_updates", "activity_corrections")


def proposal_key(event: str, destination: str, activity: str, execution: str = "normal run") -> str:
    return fingerprint([event, destination, activity, execution])


def qualify_proposals(document: dict[str, Any]) -> dict[str, Any]:
    result = {}
    for item in document["proposals"].values():
        key = proposal_key(item["source event"], item["destination account"], item["activity id"],
                           item.get("execution path", "normal run"))
        if key in result:
            raise RuntimeError("Duplicate execution-path review key")
        result[key] = {**item, "key": key, "approve": None}
    return {"version": 1, "proposals": result}


def decode_review(document: dict[str, Any], evidence: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read both public versions; keep the existing journal and internal map."""
    if document.get("version") == 3:
        return decode_compact(document, evidence)
    if type(document.get("version")) is int and document["version"] == 1:
        validate_document(document, "proposals")
        result = deepcopy(document)
        for item in result["proposals"].values():
            item["approve"] = None
        return qualify_proposals(result)
    if (set(document) != {"version", *SECTIONS}
            or type(document.get("version")) is not int or document["version"] != 2):
        raise RuntimeError("Invalid review document schema")
    proposals: dict[str, Any] = {}
    for section in SECTIONS:
        records = document[section]
        if not isinstance(records, dict):
            raise RuntimeError("Invalid keyed review section")
        for key, item in records.items():
            if (not isinstance(key, str) or not isinstance(item, dict)
                    or key in proposals or item.get("section") != section):
                raise RuntimeError("Duplicate or misplaced review proposal")
            proposals[key] = {**item, "approve": None}
    return qualify_proposals({"version": 1, "proposals": proposals})


def encode_review(document: dict[str, Any]) -> dict[str, Any]:
    proposals = document["proposals"]
    summary = {"source events": len({item["source event"] for item in proposals.values()}),
               "destination activities": len({item["activity id"] for item in proposals.values()}),
               "candidates": len(proposals), **document.get("summary", {})}
    result: dict[str, Any] = {"version": 3, "summary": summary, "groups": document.get("groups", {}),
                              "consistent": document.get("consistent", {}), **{section: {} for section in SECTIONS}}
    for key, item in document["proposals"].items():
        section = "reference_updates" if item["changed fields"] == ["comment"] else "activity_corrections"
        common = {"date", "symbol", "type", "currency", *NUMBERS, "comment", *item["changed fields"]}
        result[section][key] = {"key": key, "revision": item["review revision"],
            "source event": item["source event"], "destination activity": item["activity id"],
            "security": item["proposed values"].get("symbol"), "type": item["proposed values"].get("type"),
            "execution path": item.get("execution path", "normal run"),
            "match evidence": ("profile match" if item.get("automatic eligible") and item["match reason"] == "local calendar proximity"
                               else item["match reason"]), "profile authority": item.get("profile", "off"),
            "automatic eligible": item.get("automatic eligible", False),
            "status": item["status"], "operation fields": item["changed fields"],
            "current": {field: value for field, value in item["current values"].items() if field in common},
            "proposed": {field: value for field, value in item["proposed values"].items() if field in common},
            "numeric evidence": item.get("numeric evidence", {}),
            "observed differences": item.get("diagnostic differences", {}),
            "date context": item.get("profile date context") or item["date context"],
            "queue position": item.get("queue position"),
            "remaining eligible runs": item.get("remaining eligible runs"),
            "held scope": item["source event"] if proposal_holds(item) else None,
            "required action": ("Inspect or repair the reference that still claims this source; rejection grants no cleanup authority"
                if item.get("rejected") and item.get("recognized claim") else
                "Restore the missing or conflicting proof shown in status; yes cannot make a blocked proposal executable"
                if not item["actionable"] else
                "Use the documented historical preparation and separate operation authority"
                if item.get("execution path") == "historical maintenance" else
                "Wait for a later normal cycle; eligibility is re-evaluated"
                if item.get("automatic eligible") or item["approve"] == "yes" else
                "Association rejected; ordinary import checks still apply"
                if item.get("rejected") else "Read exact values; edit only decision to yes or reject between runs"),
            "decision": item["approve"]}
    unsigned = deepcopy(result)
    for section in SECTIONS:
        for item in unsigned[section].values():
            item["decision"] = None
    result["generation"] = fingerprint(unsigned)
    return result


def decode_compact(document: dict[str, Any], evidence: dict[str, Any] | None) -> dict[str, Any]:
    if (set(document) != {"version", "generation", "summary", "groups", "consistent", *SECTIONS}
            or any(not isinstance(document[name], dict) for name in ("summary", "groups", "consistent", *SECTIONS))):
        raise RuntimeError("Invalid compact review schema")
    if (not evidence or set(evidence) - {"journal sha256", "pending journal sha256"} != {"version", "current", "previous", "aliases", "rebuild cooldown"}
            or evidence["version"] != 1 or not isinstance(evidence["aliases"], dict)):
        raise RuntimeError("Missing or invalid private review state")
    matched = None
    for generation in (evidence["current"], evidence["previous"]):
        if generation is None:
            continue
        if (not isinstance(generation, dict) or set(generation) != {"view", "document"}
                or encode_review(generation["document"]) != generation["view"]):
            raise RuntimeError("Corrupted private review state")
        if generation["view"]["generation"] == document["generation"]:
            matched = generation
    if matched is None:
        raise RuntimeError("Unknown review generation; preserve review and state")
    result = cast(dict[str, Any], deepcopy(evidence["current"]["document"]))
    for item in result["proposals"].values():
        item["approve"] = None
    seen: set[str] = set()
    for section in SECTIONS:
        for key, displayed in document[section].items():
            expected = matched["view"][section].get(key)
            if key in seen or expected is None or not isinstance(displayed, dict) or set(displayed) != set(expected):
                raise RuntimeError("Unknown or misplaced compact review proposal")
            seen.add(key)
            old = matched["document"]["proposals"][key]
            current = result["proposals"].get(key)
            same_view = {k: v for k, v in displayed.items() if k != "decision"} == {k: v for k, v in expected.items() if k != "decision"}
            if (current and same_view and old["review revision"] == current["review revision"]
                    and old["binding"] == current["binding"] and old["actionable"] == current["actionable"]
                    and old.get("execution path") == current.get("execution path")):
                current["approve"] = displayed["decision"]
    return result


def open_review(filename: str, input_files: Sequence[str]) -> ReviewState:
    path = Path(filename).absolute()
    journal_path = Path(str(path) + ".journal.yaml")
    state_path = Path(str(path) + ".state.yaml")
    lock_path = Path(str(path) + ".lock")
    inputs = [Path(item).absolute() for item in input_files]
    for target in (path, state_path, journal_path, lock_path):
        safe_path(target, inputs)
    fd = open_lock(lock_path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original, journal_original = file_bytes(path), file_bytes(journal_path)
        state_original = file_bytes(state_path)
        evidence: dict[str, Any] = read_yaml(state_original) if state_original is not None else {
            "version": 1, "current": None, "previous": None, "aliases": {}, "rebuild cooldown": 0}
        if state_original is not None and set(evidence) - {"journal sha256", "pending journal sha256"} != {
                "version", "current", "previous", "aliases", "rebuild cooldown"}:
            raise RuntimeError("Invalid private review state")
        bound_journal = evidence.get("journal sha256")
        pending_journal = evidence.get("pending journal sha256")
        observed_journal = sha256(journal_original).hexdigest() if journal_original is not None else None
        if (bound_journal is not None or pending_journal is not None) and observed_journal not in (
                bound_journal, pending_journal if pending_journal is not None else bound_journal):
            raise RuntimeError("Review journal missing or changed; retain recovery evidence")
        if original is None and state_original is not None:
            raise RuntimeError("Review view missing with existing private state")
        document: dict[str, Any] = read_yaml(original) if original is not None else {"version": 1, "proposals": {}}
        journal = (read_yaml(journal_original) if journal_original is not None
                   else {"version": 1, "entries": {}})
        document = decode_review(document, evidence)
        if journal.get("version") not in (1, 2):
            raise RuntimeError("Invalid review journal version")
        validate_document({**journal, "version": 1}, "entries")
        for key in document["proposals"]:
            evidence["aliases"].setdefault(key, key)
        for item in document["proposals"].values():
            legacy_key = fingerprint([item["source event"], item["destination account"], item["activity id"]])
            evidence["aliases"].setdefault(legacy_key, item["key"])
        return {"path": path, "journal_path": journal_path, "inputs": inputs, "lock": fd,
                "original": original, "journal_original": journal_original,
                "document": document, "journal": journal, "state_path": state_path,
                "state_original": state_original, "evidence": evidence}
    except BaseException:
        os.close(fd)
        raise


def close_review(state: ReviewState) -> None:
    os.close(state["lock"])


def assert_unchanged(state: ReviewState) -> None:
    for target, original in ((state["path"], state["original"]),
                             (state["state_path"], state["state_original"]),
                             (state["journal_path"], state["journal_original"])):
        safe_path(target, state["inputs"])
        if file_bytes(target) != original:
            raise RuntimeError("Review or journal changed during this run; writes blocked")


def open_lock(path: Path) -> int:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o640)
    try:
        os.fchmod(fd, 0o640)
    except BaseException:
        os.close(fd)
        raise
    return fd


def atomic_bytes(path: Path, data: bytes) -> bytes:
    fd, temporary = tempfile.mkstemp(prefix=".activity-review-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o640)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return data


def atomic_yaml(path: Path, document: dict[str, Any]) -> bytes:
    return atomic_bytes(path, yaml.safe_dump(document, sort_keys=False, allow_unicode=True).encode())


def publish_review(state: ReviewState, document: dict[str, Any]) -> None:
    assert_unchanged(state)
    view = encode_review(document)
    previous = state["evidence"]["current"]
    # Keep the prior view until its successor is durable. A crash can leave
    # the operator view one generation behind, with recoverable decisions.
    if previous and previous["view"]["generation"] == view["generation"]:
        previous = state["evidence"]["previous"]
    evidence = {**state["evidence"], "previous": previous,
                "current": {"view": view, "document": deepcopy(document)}}
    state["state_original"] = atomic_yaml(state["state_path"], evidence)
    state["evidence"] = evidence
    assert_unchanged(state)
    state["original"] = atomic_yaml(state["path"], view)
    state["document"] = document


def publish_journal(state: ReviewState) -> None:
    assert_unchanged(state)
    # Stage the exact successor hash before replacing the journal. A crash at
    # either boundary accepts only the bound predecessor or exact successor.
    journal_bytes = yaml.safe_dump(state["journal"], sort_keys=False, allow_unicode=True).encode()
    digest = sha256(journal_bytes).hexdigest()
    evidence = {**state["evidence"], "pending journal sha256": digest}
    state["state_original"] = atomic_yaml(state["state_path"], evidence)
    state["evidence"] = evidence
    state["journal_original"] = atomic_bytes(state["journal_path"], journal_bytes)
    evidence = {key: value for key, value in evidence.items() if key != "pending journal sha256"}
    evidence["journal sha256"] = digest
    state["state_original"] = atomic_yaml(state["state_path"], evidence)
    state["evidence"] = evidence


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




def source_events(candidates: Sequence[Activity], source: str,
                  evidence: Mapping[str, list[dict[str, Any]]]) -> dict[str, dict[str, Any]]:
    """Use validated PDF operations, never edited review replacement values."""
    result: dict[str, dict[str, Any]] = {}
    for activity in candidates:
        if instant(activity.date) > datetime.now(UTC):
            continue
        values = {"accountId": activity.account_id, "symbol": activity.symbol,
                  "date": activity.date, "quantity": activity.quantity,
                  "unitPrice": activity.unit_price, "fee": activity.fee,
                  "comment": activity.comment, "type": activity.type,
                  "currency": activity.currency, "dataSource": activity.data_source}
        legacy = legacy_notice_identity(activity)
        marker = identity_marker(activity.comment)
        event = {"source account": source, "destination account": activity.account_id,
                 "event": marker, "payload": values, "values": plain(values),
                 "isin": activity.isin, "legacy": [legacy] if legacy else [], "legacy safe": bool(legacy),
                 "source evidence": plain(evidence.get(marker, [])),
                 "mapping": {activity.isin: activity.symbol},
                 "brokerage": plain(activity.brokerage)}
        if marker in result and result[marker]["values"] != event["values"]:
            raise RuntimeError("owned_activity_conflict")
        result[marker] = event
    return result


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


def manual_history_kind(row: dict[str, Any], event: dict[str, Any], timezone: str) -> str | None:
    """Approved BD adaptation: fee-only trades and reviewed 31-day coupons."""
    source, asset = event["values"], profile(row)
    if (marker_of(row) is not None or row.get("accountId") != event["destination account"]
            or row.get("type") != source["type"] or not activity_is_active(row)
            or asset.get("dataSource") != "YAHOO"
            or not (asset.get("symbol") == source["symbol"] or
                    (event["isin"] and asset.get("isin") == event["isin"]))
            or (asset.get("isin") and event["isin"] and asset["isin"] != event["isin"])):
        return None
    _, context = reconciliation_rules.date_eligible("permissive", source["date"], row["date"], source["type"], timezone, local_source=True)
    if "calendar distance" not in context:
        return None
    distance = int(context["calendar distance"])
    if source["type"] == "DIVIDEND":
        return "manual coupon hypothesis" if distance <= 31 else None
    if (distance <= 2 and effective_currency(row) == "EUR"
            and numeric(row["quantity"]) == numeric(source["quantity"])
            and numeric(row["unitPrice"]) == numeric(source["unitPrice"])):
        return "manual fee hypothesis"
    return None


def manual_history_pairs(events: dict[str, dict[str, Any]], rows: list[dict[str, Any]],
                         timezone: str) -> dict[tuple[str, str], str]:
    pairs = {}
    for event_id, event in events.items():
        if any(marker_of(row) == event_id or (marker_of(row) in event["legacy"]
               and row.get("accountId") == event["destination account"]) for row in rows):
            continue
        for row in rows:
            reason = manual_history_kind(row, event, timezone)
            if reason:
                pairs[event_id, row["id"]] = reason
    return pairs


def mutually_unique(pair: tuple[str, str], pairs: Mapping[tuple[str, str], object]) -> bool:
    return (sum(key[0] == pair[0] for key in pairs) == 1
            and sum(key[1] == pair[1] for key in pairs) == 1)


def manual_history_holds(events: dict[str, dict[str, Any]], rows: list[dict[str, Any]],
                         timezone: str) -> set[str]:
    """Keep unreviewed differences out of additive import; unchanged rows stay duplicates."""
    held: set[str] = set()
    pairs = manual_history_pairs(events, rows, timezone)
    for event_id, row_id in pairs:
        source = events[event_id]["values"]
        if source["type"] == "DIVIDEND" and not mutually_unique((event_id, row_id), pairs):
            held.add(event_id)
            continue
        row = next(row for row in rows if row["id"] == row_id)
        conforming = numeric(row["fee"]) == numeric(source["fee"])
        if source["type"] == "DIVIDEND":
            _, context = reconciliation_rules.date_eligible(
                "permissive", source["date"], row["date"], source["type"], timezone, local_source=True)
            conforming = (conforming and all(numeric(row[field]) == numeric(source[field])
                          for field in ("quantity", "unitPrice"))
                          and effective_currency(row) == source["currency"]
                          and context.get("calendar distance") == "0")
        if not conforming:
            held.add(event_id)
    return held


def candidate_reason(row: dict[str, Any], event: dict[str, Any], exact_exists: bool,
                     timezone: str = "UTC") -> str | None:
    reference = marker_of(row)
    if reference == event["event"]:
        return "exact reference"
    if reference in event["legacy"]:
        return "legacy alias"
    if exact_exists or (reference and reference.startswith("BD#v3#")):
        return None
    source, asset = event["values"], profile(row)
    if (row.get("accountId") != event["destination account"] or row.get("type") != source["type"]
            or effective_currency(row) != "EUR" or not activity_is_active(row)
            or asset.get("dataSource") != "YAHOO"
            or not (asset.get("symbol") == source["symbol"] or
                    (event["isin"] and asset.get("isin") == event["isin"]))):
        return None
    ok, _ = reconciliation_rules.date_eligible("permissive", source["date"], row["date"], source["type"], timezone)
    return "local calendar proximity" if ok else None


def automatic_pairs(events: dict[str, dict[str, Any]], rows: list[dict[str, Any]],
                    name: str, timezone: str, rejected: set[tuple[str, str]] | None = None
                    ) -> dict[tuple[str, str], dict[str, Any]]:
    """Build all eligible edges before selecting mutually unique pairs."""
    edges: dict[tuple[str, str], dict[str, Any]] = {}
    for event_id, event in events.items():
        exact = any(marker_of(row) == event_id or marker_of(row) in event["legacy"] for row in rows)
        for row in rows:
            if (event_id, row["id"]) in (rejected or set()):
                continue
            try:
                reason = candidate_reason(row, event, exact, timezone)
                reference = marker_of(row)
                asset, source = profile(row), event["values"]
                recognized = reference == event_id or (reference in event["legacy"]
                              and (source["type"] != "DIVIDEND" or event["legacy safe"]))
                if (reason is None or name == "off" or (name == "conservative" and not recognized)
                        or row.get("accountId") != event["destination account"]
                        or row.get("type") != source["type"] or not activity_is_active(row)
                        or asset.get("dataSource") != "YAHOO"
                        or asset.get("symbol") != source["symbol"]
                        or effective_currency(row) != source["currency"]
                        or (asset.get("isin") and event["isin"] and asset["isin"] != event["isin"])
                        or (reference and reference.startswith("BD#v3#") and reference != event_id)):
                    continue
                current = values_of(row)
                if reference in event["legacy"] and source["type"] != "DIVIDEND":
                    # Mapping authorizes identity only. No financial tolerance
                    # can be used to fold a later correction into migration.
                    edges[event_id, row["id"]] = {"numeric evidence": {}, "profile date context": {"timezone": timezone}}
                    continue
                date_ok, date_context = reconciliation_rules.date_eligible(name, source["date"], current["date"], source["type"], timezone)
                numbers = reconciliation_rules.numeric_evidence(event, current)
                quantity_ok = (numeric(source["quantity"]) == numeric(current["quantity"])
                               or source["type"] == "DIVIDEND")
                amount_ok = reconciliation_rules.gross_within_limits(name,
                    Decimal(numbers["source gross"]), Decimal(numbers["destination gross"]), numbers["currency"])
                if date_ok and quantity_ok and amount_ok:
                    edges[event_id, row["id"]] = {"numeric evidence": numbers, "profile date context": date_context}
            except (RuntimeError, ValueError, ArithmeticError, KeyError):
                continue
    return {pair: evidence for pair, evidence in edges.items()
            if sum(other[0] == pair[0] for other in edges) == 1
            and sum(other[1] == pair[1] for other in edges) == 1}


PROPOSAL_FIELDS = {"key", "source account", "source event", "destination account", "activity id",
                   "match reason", "current values", "proposed values", "changed fields", "status",
                   "approve", "actionable", "binding", "date context", "review revision"}
DISPLAY_FIELDS = {"section", "evidence level", "execution path"}
AUTOMATIC_FIELDS = {"automatic eligible", "profile", "numeric evidence", "profile date context", "ttf eligible"}
EVIDENCE_FIELDS = {"source evidence", "diagnostic differences"}
REJECTION_FIELDS = {"rejection binding", "rejected", "rejection cooldown", "recognized claim"}
QUEUE_FIELDS = {"first eligible", "queue position", "remaining eligible runs"}


def association_binding(event: dict[str, Any], current: dict[str, Any],
                        occupied: list[Any], reference: str | None) -> str:
    fields = ("id", "accountId", "accountUserId", "userId", "symbolProfileId", "assetProfile",
              "date", "quantity", "unitPrice", "currency", "symbol", "type")
    target = {field: current.get(field) for field in fields}
    source = {field: value for field, value in event["values"].items() if field not in ("fee", "tags")}
    raw = event["source evidence"]
    return fingerprint([event["source account"], event["destination account"], source, raw,
                        target, reference, event["mapping"], occupied])


def proposal_holds(item: dict[str, Any]) -> bool:
    if not item.get("rejected"):
        return True
    if item.get("recognized claim") or item["status"] == "source unavailable":
        return True
    return item["status"] not in ("rejected association", "rejected target absent")


def _validate_proposal_bindings(previous: dict[str, Any], accounts: dict[str, str],
                                journal_bindings: set[tuple[str, str, str]] | None) -> None:
    for key, old in previous.items():
        if (set(old) - AUTOMATIC_FIELDS - EVIDENCE_FIELDS - REJECTION_FIELDS - QUEUE_FIELDS not in (PROPOSAL_FIELDS, PROPOSAL_FIELDS | DISPLAY_FIELDS) or old["key"] != key
                or (old["destination account"] != accounts.get(old["source account"])
                    and (old["source event"], old["destination account"], old["activity id"])
                    not in (journal_bindings or set()))
                or not isinstance(old["source event"], str)
                or not old["source event"].startswith(f"BD#v3#{old['source account']}:")
                or not isinstance(old["activity id"], str)
                or not isinstance(old["review revision"], str)
                or re.fullmatch(r"[0-9a-f]{32}", old["review revision"]) is None
                or key != proposal_key(old["source event"], old["destination account"], old["activity id"], old.get("execution path", "normal run"))):
            raise RuntimeError("Unbound or invalid review proposal")


@dataclass(frozen=True)
class _ProposalChanges:
    current: dict[str, Any]
    proposed: dict[str, Any]
    changes: list[str]
    diagnostics: dict[str, Any]
    status: str
    actionable: bool
    ttf: bool


def _proposal_changes(row: dict[str, Any], event_id: str, event: dict[str, Any], reason: str,
                      occupied: list[Any], events: dict[str, dict[str, Any]],
                      migration_pairs: dict[tuple[str, str], dict[str, Any]],
                      manual_pairs: dict[tuple[str, str], str], timezone: str) -> _ProposalChanges | None:
    """Return no replacement when the matching activity already satisfies the event."""
    current: dict[str, Any] = {}
    proposed = {key: value for key, value in event["values"].items() if key in REPLACED}
    status, actionable = "pending", True
    changes: list[str] = []
    diagnostics: dict[str, Any] = {}
    ttf = False
    try:
        current = values_of(row)
        proposed = {**current, **proposed}
        legacy_trade = marker_of(row) in event["legacy"] and event["values"]["type"] != "DIVIDEND"
        legacy_dividend = (marker_of(row) in event["legacy"] and event["values"]["type"] == "DIVIDEND"
                           and (event["legacy safe"] or (event_id, row["id"]) in migration_pairs))
        source = event["values"]
        manual = reason.startswith("manual ")
        manual_coupon = reason == "manual coupon hypothesis"
        asset = profile(row)
        if (row.get("accountId") != event["destination account"]
                or row.get("type") != source["type"] or (effective_currency(row) != "EUR" and not manual_coupon)
                or asset.get("symbol") != source["symbol"] or asset.get("dataSource") != "YAHOO"
                or (asset.get("isin") and event["isin"] and asset["isin"] != event["isin"])
                or (source["type"] != "DIVIDEND" and numeric(current["quantity"]) != numeric(source["quantity"]))):
            raise RuntimeError("owned_activity_conflict" if reason == "exact reference"
                               else "Immutable activity fields or ISIN conflict")
        if instant(current["date"]) > datetime.now(UTC):
            raise RuntimeError("Future destination activity")
        if (not manual and reason != "exact reference" and not legacy_trade and not legacy_dividend
                and all(numeric(current[key]) == numeric(proposed[key]) for key in NUMBERS)):
            # Approved BD duplicate contract, reusing sync._manual_exact:
            # unchanged legacy values need no authority to replace a hash.
            return None
        proposed["comment"] = current["comment"] if manual else replacement_comment(row, event)
        if reason == "manual fee hypothesis":
            proposed = {**current, "fee": source["fee"]}
        _, date_context = reconciliation_rules.date_eligible(
            "permissive", source["date"], current["date"], source["type"], timezone, local_source=True)
        if manual and date_context.get("calendar distance") == "0":
            proposed["date"] = current["date"]
        diagnostics = {field: {"current": current[field], "source": proposed[field]}
                       for field in changed_fields(current, proposed)}
        if legacy_trade or legacy_dividend:
            proposed = {**current, "comment": proposed["comment"]}
        reference = marker_of(row)
        if reference and reference.startswith(("BD#v1#", "BD#v2#")) and reference not in event["legacy"]:
            raise RuntimeError("Missing reproducible legacy identity inputs")
        changes = changed_fields(current, proposed)
        # Dedicated TTF authority changes only fee, even on unowned BUYs.
        ttf = (not legacy_trade and not legacy_dividend
               and source["type"] == "BUY" and event.get("brokerage") is not None
               and numeric(source["fee"]) > numeric(event["brokerage"])
               and numeric(current["fee"]) == numeric(event["brokerage"])
               and instant(current["date"]) == instant(source["date"])
               and numeric(current["quantity"]) == numeric(source["quantity"])
               and numeric(current["unitPrice"]) == numeric(source["unitPrice"]))
        if ttf:
            proposed = {**current, "fee": source["fee"]}
            changes = ["fee"]
        payload = update_payload(row, proposed)
        expected_row(row, payload)
        if row.get("accountId") != event["destination account"]:
            raise RuntimeError("Conflicting destination account ownership")
        if len(occupied) > 1 and not (legacy_dividend and (event_id, row["id"]) in migration_pairs
                                     and not any(item[2] == event_id for item in occupied)):
            raise RuntimeError("Reference occupancy conflict")
        if legacy_trade and sum(other["destination account"] == event["destination account"]
                                and marker_of(row) in other["legacy"] for other in events.values()) != 1:
            raise RuntimeError("Conflicting current source claims to legacy activity")
        if marker_of(row) in event["legacy"] and not legacy_trade and not legacy_dividend:
            raise RuntimeError("legacy aggregate cannot identify one action")
        changes = changed_fields(current, proposed)
        if manual and not mutually_unique((event_id, row["id"]), manual_pairs):
            raise RuntimeError("Competing manual source or destination candidates")
        if not changes and (marker_of(row) == event_id or manual):
            return None
    except (RuntimeError, ValueError, OverflowError, UnicodeError) as exc:
        if str(exc) == "owned_activity_conflict":
            raise
        actionable, status = False, str(exc)
        changes = sorted(REPLACED) if not current else changes
    return _ProposalChanges(current, proposed, changes, diagnostics, status, actionable, ttf)


def _build_proposal(key: str, row: dict[str, Any], event_id: str, event: dict[str, Any], reason: str,
                    occupied: list[Any], previous: dict[str, Any], replacement: _ProposalChanges,
                    automatic: dict[tuple[str, str], dict[str, Any]], reconciliation: str) -> dict[str, Any]:
    current, proposed, changes = replacement.current, replacement.proposed, replacement.changes
    status, actionable = replacement.status, replacement.actionable
    binding = fingerprint([event, current, occupied])
    item = {"key": key, "source account": event["source account"], "source event": event_id,
            "destination account": event["destination account"], "activity id": row["id"],
            "match reason": reason, "current values": current, "proposed values": proposed,
            "changed fields": changes, "status": status, "approve": None,
            "actionable": actionable, "binding": binding, "review revision": uuid4().hex,
            "source evidence": plain({**event, "payload": wire_values(event["payload"])}),
            "diagnostic differences": replacement.diagnostics,
            "date context": "Full instants; proximity uses local calendar dates"}
    item.update(section="reference_updates" if changes == ["comment"] else "activity_corrections",
                **{"evidence level": ("blocked" if not actionable else
                                     "exact" if reason == "exact reference" else "probable"),
                   "execution path": "normal run"})
    old = previous.get(key)
    if old:
        ignored = {"approve", "status", "review revision", *AUTOMATIC_FIELDS, *EVIDENCE_FIELDS, *REJECTION_FIELDS, *QUEUE_FIELDS}
        comparison = {k: v for k, v in old.items() if k not in ignored}
        if comparison == {k: v for k, v in item.items() if k not in ignored}:
            item["approve"] = old["approve"] if actionable else None
            item["review revision"] = old["review revision"]
        else:
            item["status"] = "changed evidence; approval cleared" if actionable else status
    auto = automatic.get((event_id, row["id"]))
    try:
        numbers = reconciliation_rules.numeric_evidence(event, current)
    except (RuntimeError, KeyError, ArithmeticError, ValueError):
        numbers = {"cause": "Missing or unsupported exact financial evidence"}
    item.update({"automatic eligible": bool(auto and actionable and not reason.startswith("manual ")), "profile": reconciliation, "ttf eligible": bool(replacement.ttf and actionable),
                 "numeric evidence": numbers,
                 "profile date context": auto["profile date context"] if auto else {}})
    association = association_binding(event, current, occupied, marker_of(row)) if current else None
    item.update({"rejection binding": association, "rejected": False,
                 "rejection cooldown": int(bool(old and old.get("approve") == "yes"
                                                and item["approve"] is None)),
                 "recognized claim": marker_of(row) == event_id or marker_of(row) in event["legacy"]})
    if old and (old.get("approve") == "reject" or (old.get("rejected") and old.get("approve") is None)):
        if association and association == old.get("rejection binding") and activity_is_active(row):
            item.update({"approve": "reject", "rejected": True, "automatic eligible": False,
                         "status": "rejected association"})
        else:
            item.update({"approve": None, "rejection cooldown": 1, "automatic eligible": False,
                         "status": "association changed; rejection cleared"})
    elif old and old.get("rejection cooldown"):
        # This blank candidate was published during the prior cycle.
        item["rejection cooldown"] = 0
    return item


def _discover_proposals(previous: dict[str, Any], events: dict[str, dict[str, Any]],
                        rows: list[dict[str, Any]], reconciliation: str, timezone: str
                        ) -> tuple[dict[str, Any], set[str], set[str]]:
    result: dict[str, Any] = {}
    satisfied: set[str] = set()
    automatic = automatic_pairs(events, rows, reconciliation, timezone)
    migration_pairs = automatic_pairs(events, rows, "permissive", timezone)
    manual_pairs = manual_history_pairs(events, rows, timezone)
    manual_conforming: set[str] = set()
    historical_pairs = {(item["source event"], item["destination account"], item["activity id"])
                        for item in previous.values() if item.get("execution path") == "historical maintenance"}
    for event_id, event in sorted(events.items()):
        exact_exists = any(marker_of(row) == event_id or (marker_of(row) in event["legacy"]
                           and row.get("accountId") == event["destination account"]) for row in rows)
        occupied = sorted((row["id"], row.get("accountId"), marker_of(row)) for row in rows
                          if marker_of(row) == event_id or (marker_of(row) in event["legacy"]
                          and row.get("accountId") == event["destination account"]))
        for row in sorted(rows, key=lambda item: item["id"]):
            try:
                reason = manual_pairs.get((event_id, row["id"])) or candidate_reason(row, event, exact_exists, timezone)
            except RuntimeError:
                continue
            if reason is None:
                continue
            if (event_id, event["destination account"], row["id"]) in historical_pairs:
                continue
            key = proposal_key(event_id, event["destination account"], row["id"])
            replacement = _proposal_changes(row, event_id, event, reason, occupied, events,
                                            migration_pairs, manual_pairs, timezone)
            if replacement is None:
                satisfied.add(event_id)
                if reason == "manual coupon hypothesis":
                    manual_conforming.add(event_id)
                continue
            result[key] = _build_proposal(key, row, event_id, event, reason, occupied, previous,
                                          replacement, automatic, reconciliation)
    return result, satisfied, manual_conforming


def _retain_previous_proposals(result: dict[str, Any], previous: dict[str, Any],
                               events: dict[str, dict[str, Any]], by_id: dict[str, dict[str, Any]],
                               satisfied: set[str]) -> None:
    # Keep missing targets and unavailable sources; reassignment needs positive evidence.
    for key, old in previous.items():
        event_id = old["source event"]
        if event_id in satisfied or key in result:
            continue
        if old.get("execution path") == "historical maintenance":
            result[key] = {**old, "automatic eligible": False}
            continue
        if event_id not in events:
            result[key] = {**old, "status": "source unavailable", "actionable": False,
                           "approve": None, "automatic eligible": False, "ttf eligible": False}
            continue
        retained_row = by_id.get(old["activity id"])
        assigned_elsewhere = False
        if retained_row is not None:
            try:
                row = retained_row
                other = marker_of(row)
                assigned_elsewhere = bool(other and other.startswith("BD#v3#") and other != event_id
                                          and row.get("accountId") == old["destination account"]
                                          and activity_is_active(row) and profile(row).get("dataSource") == "YAHOO")
                values_of(row)
            except RuntimeError:
                assigned_elsewhere = False
        if not assigned_elsewhere:
            result[key] = {**old, "status": "target missing or unavailable", "actionable": False, "approve": None}
            if retained_row is None and old.get("rejected"):
                result[key].update({"status": "rejected target absent", "approve": "reject"})
        elif old.get("rejected"):
            result[key] = {**old, "status": "association changed; rejection cleared", "rejected": False,
                           "approve": None, "actionable": False, "automatic eligible": False}


def _set_proposal_eligibility(result: dict[str, Any], previous: dict[str, Any],
                              events: dict[str, dict[str, Any]], rows: list[dict[str, Any]],
                              reconciliation: str, timezone: str) -> None:
    rejected = {(item["source event"], item["activity id"]) for item in result.values() if item.get("rejected")}
    automatic = automatic_pairs(events, rows, reconciliation, timezone, rejected)
    eligible_at = datetime.now(UTC).isoformat()
    for item in result.values():
        item["automatic eligible"] = bool(item.get("execution path") == "normal run"
            and item["actionable"] and not item.get("rejection cooldown")
            and item["source event"] in events and ((not item["match reason"].startswith("manual ")
                and (item["source event"], item["activity id"]) in automatic)
                or (item.get("ttf eligible") and sum(other["source event"] == item["source event"] or other["activity id"] == item["activity id"] for other in result.values()) == 1)))
        old = previous.get(item["key"])
        retained = old.get("first eligible") if old and old["review revision"] == item["review revision"] else None
        eligible = item.get("automatic eligible") or (item["approve"] == "yes" and item["actionable"])
        item["first eligible"] = retained or (eligible_at if eligible else None)


def refresh_proposals(previous: dict[str, Any], events: dict[str, dict[str, Any]],
                      rows: list[dict[str, Any]], accounts: dict[str, str],
                      journal_bindings: set[tuple[str, str, str]] | None = None,
                      *, reconciliation: str = "off", timezone: str = "UTC"
                      ) -> tuple[dict[str, Any], set[str]]:
    """Rebuild evidence; file fields never become replacement input."""
    by_id = {row["id"]: row for row in rows}
    if len(by_id) != len(rows):
        raise RuntimeError("Duplicate destination activity IDs")
    _validate_proposal_bindings(previous, accounts, journal_bindings)
    result, satisfied, manual_conforming = _discover_proposals(previous, events, rows, reconciliation, timezone)
    _retain_previous_proposals(result, previous, events, by_id, satisfied)
    result = {key: item for key, item in result.items() if item["source event"] not in satisfied}
    _set_proposal_eligibility(result, previous, events, rows, reconciliation, timezone)
    return result, {item["source event"] for item in result.values() if proposal_holds(item)} | manual_conforming


def approved_proposals(proposals: dict[str, Any]) -> list[dict[str, Any]]:
    approved = []
    for item in proposals.values():
        choice = item["approve"]
        if choice is None:
            continue
        if type(choice) is str and choice == "yes":
            approved.append(item)
        elif choice == "reject" and item.get("rejected"):
            continue
        else:
            log.warning("Review choice skipped for account %s activity %s; only literal yes approves",
                        item["destination account"], item["activity id"])
    return approved


def selected_proposals(proposals: dict[str, Any]) -> list[dict[str, Any]]:
    manual = approved_proposals(proposals)
    selected = manual + [item for item in proposals.values() if item.get("automatic eligible")
                          and item["approve"] is None and item["actionable"]
                          and item.get("execution path") == "normal run"]
    candidates = [item for item in proposals.values() if proposal_holds(item)]
    unique = []
    for item in selected:
        competitors = [other for other in candidates if other["key"] != item["key"]
                       and (other["source event"] == item["source event"]
                            or other["activity id"] == item["activity id"])]
        if competitors:
            item["status"] = "Competing source or destination candidates; pair held"
            log.warning("Review pair held for activity %s; competing candidates", item["activity id"])
        else:
            unique.append(item)
    # Association ambiguity holds related events. Only uncertain requests hold
    # every financial write in the account.
    return unique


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




# IBKR 23cb762 activity-correction-review: qualified uncapped sequential budget.
# Exact candidate acceptance must qualify this delay in both native BD labs.
CORRECTION_DELAY_SECONDS = 150.0
RECOVERY_WAITS = (0, 2, 5, 10)


def snapshot_rows(config: dict[str, Any]) -> list[dict[str, Any]]:
    index = ghostfolio.read_activities(config["_settings"], config["_token"])
    if len(index.raw_rows) != len(index.rows):
        raise RuntimeError("activities_unavailable")
    return list(index.raw_rows)


def conflicting_readback(rows: list[dict[str, Any]], observed: dict[str, Any]) -> bool:
    """A confirmed ID cannot hide an extra occupied or financially equal row."""
    reference = marker_of(observed)
    current = values_of(observed)
    for row in rows:
        if row["id"] == observed["id"]:
            continue
        if reference and marker_of(row) == reference:
            return True
        if row.get("accountId") != observed.get("accountId") or not activity_is_active(row):
            continue
        other = values_of(row)
        fields = ("type", "currency", "symbol", "dataSource", *NUMBERS)
        if (all(other.get(field) == current.get(field) for field in fields)
                and instant(other["date"]) == instant(current["date"])):
            return True
    return False


def recovery_read(config: dict[str, Any], entry: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    observed = None
    for wait in RECOVERY_WAITS:
        if wait:
            time.sleep(wait)
        try:
            rows = snapshot_rows(config)
            observed = next((row for row in rows if row["id"] == entry["activity id"]), None)
            if observed is not None and row_matches(observed, entry["after"]):
                if conflicting_readback(rows, observed):
                    log.error("Extra conflicting activity evidence; correction remains pending")
                    break
                return True, observed
            # Drift is a conclusive refusal, not a reason to keep polling.
            if observed is not None and not row_matches(observed, entry["before"]):
                break
        except Exception:
            observed = None
    try:
        observed_values = values_of(observed) if observed is not None else None
        expected_values = values_of(entry["after"])
    except (RuntimeError, KeyError):
        observed_values = None
        expected_values = {}
    differences = (sorted(key for key in set(expected_values) | set(observed_values)
                          if observed_values.get(key) != expected_values.get(key))
                   if observed_values is not None else ["unavailable activity evidence"])
    log.error("Review account %s activity %s remains blocked; expected %s; observed differences %s",
              entry["destination account"], entry["activity id"],
              {key: entry["after"].get(key) for key in REPLACED if key != "symbol"}, differences)
    return False, observed


JOURNAL_FIELDS = {"source event", "destination account", "activity id", "host", "binding", "before",
                  "after", "request", "status", "verified result", "proposal key", "review revision"}


def validate_journal(state: ReviewState, config: dict[str, Any]) -> None:
    for key, entry in state["journal"]["entries"].items():
        if (set(entry) not in (JOURNAL_FIELDS, JOURNAL_FIELDS | {"authority", "eligibility"})
                or entry.get("authority", "manual") not in ("manual", "ttf", "conservative", "balanced", "permissive")
                or entry["host"] != config["ghost_host"]
                or entry["status"] not in ("pending", "confirmed")
                or not isinstance(entry["before"], dict) or not isinstance(entry["after"], dict)
                or entry["before"].get("id") != entry["activity id"]
                or entry["after"].get("id") != entry["activity id"]
                or entry["before"].get("accountId") != entry["destination account"]
                or entry["after"].get("accountId") != entry["destination account"]
                or entry["proposal key"] not in (
                    fingerprint([entry["source event"], entry["destination account"], entry["activity id"]]),
                    proposal_key(entry["source event"], entry["destination account"], entry["activity id"]))
                or not isinstance(entry["review revision"], str)
                or re.fullmatch(r"[0-9a-f]{32}", entry["review revision"]) is None
                or key != fingerprint([entry["proposal key"], entry["review revision"]])):
            raise RuntimeError("Invalid or unbound review journal")


@dataclass(frozen=True)
class _ReviewRun:
    state: ReviewState
    config: dict[str, Any] = dataclass_field(repr=False)
    events: dict[str, dict[str, Any]]
    accounts: dict[str, str]
    simulated: bool
    rebuilt_cooling: bool
    journal_bindings: set[tuple[str, str, str]]
    cooling: set[str]
    counts: dict[str, int]
    corrected_targets: set[str]
    consistent: dict[str, Any]


@dataclass(frozen=True)
class _ReviewRecovery:
    unresolved: set[str]
    unresolved_events: set[str]
    recovered_events: set[str]


def _count_completed(run: _ReviewRun, entry: dict[str, Any]) -> None:
    counts, corrected_targets = run.counts, run.corrected_targets
    counts["manually corrected" if entry.get("authority", "manual") == "manual" else "automatically corrected"] += 1
    corrected_targets.add(entry["activity id"])
    counts["corrected targets"] = len(corrected_targets)
    if changed_fields(entry["before"], entry["after"]) == ["comment"]:
        counts["reference migrations"] += 1


def _publish_proposals(run: _ReviewRun, proposals: dict[str, Any]) -> None:
    publish_review(run.state, {"version": 1, "proposals": proposals, "consistent": run.consistent,
        "groups": reconciliation_rules.group_diagnosis(run.events, proposals),
        "summary": {"profile": run.config.get("activity_reconciliation", "off"),
                    "simulation": run.simulated, "outcomes": dict(run.counts),
                    "queue estimate": "Current eligible inventory; later runs revalidate; no completion promise"}})


def _refresh_review(run: _ReviewRun, previous: dict[str, Any],
                    current_rows: list[dict[str, Any]]) -> tuple[dict[str, Any], set[str]]:
    config, cooling = run.config, run.cooling
    fresh, current_held = refresh_proposals(previous, run.events, current_rows, run.accounts, run.journal_bindings,
        reconciliation=config.get("activity_reconciliation", "off"), timezone=config["timezone"] or "UTC")
    cooling.update(key for key, item in fresh.items() if item.get("rejection cooldown"))
    for key, item in fresh.items():
        if key in cooling:
            item["rejection cooldown"] = 1
        if key in cooling or run.rebuilt_cooling:
            item["automatic eligible"] = False
    return fresh, current_held


def _recover_pending_corrections(run: _ReviewRun) -> _ReviewRecovery:
    state, config = run.state, run.config
    unresolved: set[str] = set()
    unresolved_events: set[str] = set()
    recovered_events: set[str] = set()
    for entry in state["journal"]["entries"].values():
        if entry["status"] == "confirmed":
            # A confirmed journal never overrides current source/target evidence.
            continue
        if entry["destination account"] not in run.accounts.values():
            unresolved.add(entry["destination account"])
            unresolved_events.add(entry["source event"])
            log.error("Pending review activity %s has no configured destination account %s; writes blocked",
                      entry["activity id"], entry["destination account"])
            continue
        matched, _ = recovery_read(config, entry)
        if matched and not run.simulated:
            entry["status"] = "confirmed"
            entry["verified result"] = entry["after"]
            publish_journal(state)
            recovered_events.add(entry["source event"])
            _count_completed(run, entry)
        else:
            unresolved.add(entry["destination account"])
            unresolved_events.add(entry["source event"])
    return _ReviewRecovery(unresolved, unresolved_events, recovered_events)


def _prepare_review_queue(run: _ReviewRun, recovery: _ReviewRecovery, original: dict[str, Any],
                          rows: list[dict[str, Any]]) -> tuple[dict[str, Any], set[str], list[dict[str, Any]]]:
    state, config, events = run.state, run.config, run.events
    consistent, counts = run.consistent, run.counts
    unresolved_events, recovered_events = recovery.unresolved_events, recovery.recovered_events
    consumed = {(state["evidence"]["aliases"].get(entry["proposal key"], entry["proposal key"]), entry["review revision"])
                for entry in state["journal"]["entries"].values() if entry["status"] == "confirmed"}
    remaining_previous = {key: item for key, item in original.items()
                          if (key, item["review revision"]) not in consumed}
    refreshed, held = _refresh_review(run, remaining_previous, snapshot_rows(config))
    for event_id, event in events.items():
        if event_id in unresolved_events | recovered_events or any(item["source event"] == event_id for item in refreshed.values()):
            continue
        matches = [row for row in rows if marker_of(row) == event_id]
        if len(matches) == 1:
            consistent[event_id] = {"destination activity": matches[0]["id"], "security": event["values"]["symbol"],
                                    "type": event["values"]["type"], "status": "already consistent"}
    counts["already consistent"] = len(consistent)
    approved = selected_proposals(refreshed)
    # Simulation cannot consume a proposal whose pending request now appears applied.
    for key, old in original.items():
        if old["source event"] in unresolved_events:
            refreshed[key] = {**old, "status": "unresolved request; account writes blocked"}
    for position, item in enumerate(sorted(approved, key=lambda item: (item.get("first eligible") or "", item["key"])), 1):
        item["queue position"] = position
        item["remaining eligible runs"] = 1
    _publish_proposals(run, refreshed)
    return refreshed, held, approved


def _send_correction(run: _ReviewRun, item: dict[str, Any], current: dict[str, Any],
                     row: dict[str, Any], payload: dict[str, Any], after: dict[str, Any],
                     request_key: str) -> bool:
    state, config = run.state, run.config
    account = item["destination account"]
    source_check = config.get("_source_check")
    if source_check is not None:
        source_check()
    entry = {"review revision": current["review revision"], "proposal key": item["key"], "source event": item["source event"], "destination account": account,
             "activity id": row["id"], "host": config["ghost_host"], "binding": current["binding"],
             "before": values_of(row), "after": after, "request": plain(wire_values(payload)),
             "status": "pending", "verified result": None,
             "authority": proposal_authority(current),
             "eligibility": {"policy version": reconciliation_rules.POLICY_VERSION,
                             "timezone": config["timezone"],
                             "dates": current.get("profile date context", {}),
                             "numeric evidence": current.get("numeric evidence", {})}}
    state["journal"]["version"] = 2
    state["journal"]["entries"][request_key] = entry
    publish_journal(state)
    assert_unchanged(state)
    access_error = None
    try:
        ghostfolio.update_reviewed_activity(config["_settings"], config["_token"], payload)
    except ghostfolio.GhostfolioAccessError as exc:
        access_error = exc
    except RuntimeError:
        # A rejected status is still not proof that the destination is unchanged.
        log.error("Review request for account %s activity %s needs readback", account, row["id"])
    matched, _ = recovery_read(config, entry)
    if not matched:
        if access_error is not None:
            raise access_error
        return False
    entry["status"] = "confirmed"
    entry["verified result"] = after
    publish_journal(state)
    _count_completed(run, entry)
    return True


def _dispatch_corrections(run: _ReviewRun, recovery: _ReviewRecovery, blocked: set[str],
                          refreshed: dict[str, Any], held: set[str], approved: list[dict[str, Any]]
                          ) -> tuple[dict[str, Any], set[str], set[str]]:
    state, config, events = run.state, run.config, run.events
    simulated, counts = run.simulated, run.counts
    executed = 0
    previews: set[str] = set()
    for item in sorted(approved, key=lambda item: (item.get("first eligible") or "", item["key"])):
        account = item["destination account"]
        if (recovery.unresolved or any(entry["status"] != "confirmed" for entry in state["journal"]["entries"].values())
                or account in blocked or item["source event"] not in events or not item["actionable"]
                or item["key"] not in refreshed or item.get("execution path") != "normal run"):
            continue
        if simulated:
            counts["would correct"] += 1
            previews.add(item["key"])
            item["status"] = "would correct"
            log.info("DRY RUN would correct activity %s; authority=%s; fields=%s", item["activity id"],
                     proposal_authority(item), item["changed fields"])
            continue
        if executed or recovery.recovered_events or any(
                entry["status"] == "confirmed" for entry in state["journal"]["entries"].values()):
            time.sleep(CORRECTION_DELAY_SECONDS)
        assert_unchanged(state)
        fresh_rows = snapshot_rows(config)
        fresh, held = _refresh_review(run, refreshed, fresh_rows)
        current = fresh.get(item["key"])
        fresh_selection = selected_proposals(fresh)
        authorized = current is not None and any(candidate["key"] == item["key"] for candidate in fresh_selection)
        if not authorized or current is None or account in blocked or not current["actionable"]:
            log.error("Review evidence changed before dispatch; account %s blocked", account)
            blocked.add(account)
            refreshed = fresh
            continue
        row = next(row for row in fresh_rows if row["id"] == item["activity id"])
        payload = update_payload(row, current["proposed values"])
        try:
            after = expected_row(row, payload)
        except RuntimeError as exc:
            refreshed[item["key"]] = {**current, "actionable": False, "status": str(exc), "approve": None}
            continue
        # The journal key is stable across restarts. No pending logical request is
        # replaced or retried, including after local review deletion.
        request_key = fingerprint([item["key"], current["review revision"]])
        existing = state["journal"]["entries"].get(request_key)
        if existing is not None and existing["status"] != "confirmed":
            blocked.add(account)
            continue
        matched = _send_correction(run, item, current, row, payload, after, request_key)
        executed += 1
        if not matched:
            blocked.add(account)
            break
        refreshed = {key: candidate for key, candidate in refreshed.items()
                     if candidate["source event"] != item["source event"]}
        _publish_proposals(run, refreshed)
    # Rediscover new context and release reassigned alternatives after confirmed PUTs.
    if not simulated and executed:
        refreshed, held = _refresh_review(run, refreshed, snapshot_rows(config))
    return refreshed, held, previews


def _finish_review(run: _ReviewRun, refreshed: dict[str, Any], held: set[str], blocked: set[str],
                   unresolved_events: set[str], previews: set[str]) -> set[str]:
    state, config, counts = run.state, run.config, run.counts
    deferred = selected_proposals(refreshed)
    counts["automatic work deferred"] = len({item["source event"] for item in deferred
        if item["destination account"] not in blocked and item["key"] not in previews})
    counts["rejected association"] = sum(bool(item.get("rejected")) for item in refreshed.values())
    counts["blocked"] = len(unresolved_events | {item["source event"] for item in refreshed.values()
        if not item["actionable"] or item["destination account"] in blocked})
    counts["manual review required"] = len({item["source event"] for item in refreshed.values()
        if item["actionable"] and not item.get("automatic eligible") and item["approve"] != "yes"
        and not item.get("rejected")})
    queue = [item for item in deferred if item["destination account"] not in blocked and item["key"] not in previews]
    for position, item in enumerate(sorted(queue, key=lambda item: (item.get("first eligible") or "", item["key"])), 1):
        item["queue position"] = position
        item["remaining eligible runs"] = 1
        if item["destination account"] not in blocked and item["key"] not in previews:
            item["status"] = "automatic work deferred"
    _publish_proposals(run, refreshed)
    outcome = config.get("_outcome")
    if outcome is not None:
        outcome["reconciliation"] = dict(counts)
    held = {item["source event"] for item in refreshed.values() if proposal_holds(item)} | unresolved_events | held
    pending = {entry["source event"] for entry in state["journal"]["entries"].values()
               if entry["status"] != "confirmed"}
    report_review_outcome(state, config, refreshed, held, pending)
    return held


def _process_review(state: ReviewState, config: dict[str, Any], events: dict[str, dict[str, Any]],
                   accounts: dict[str, str]) -> tuple[set[str], set[str]]:
    """Recover, refresh and dispatch sequentially before any ordinary writes."""
    assert_unchanged(state)
    validate_journal(state, config)
    original = state["document"]["proposals"]
    from ghostfolio_boursedirect_sync.outcome import RECONCILIATION_COUNTS

    simulated = bool(config["dry_run"])
    rebuilt_cooling = state["evidence"]["rebuild cooldown"] > 1
    if not simulated and state["evidence"]["rebuild cooldown"]:
        state["evidence"]["rebuild cooldown"] -= 1
    # Journal-owned historical proposals may outlive a configured account.
    # This does not permit dispatch without a fresh source and matching target.
    journal_bindings = {(entry["source event"], entry["destination account"], entry["activity id"])
                        for entry in state["journal"]["entries"].values()}
    run = _ReviewRun(state, config, events, accounts, simulated, rebuilt_cooling, journal_bindings,
                     set(), dict.fromkeys(RECONCILIATION_COUNTS, 0), set(), {})
    rows = snapshot_rows(config)
    # Validate every file binding before any journal completion or correction.
    _refresh_review(run, original, rows)
    recovery = _recover_pending_corrections(run)
    blocked = set(recovery.unresolved)
    refreshed, held, approved = _prepare_review_queue(run, recovery, original, rows)
    refreshed, held, previews = _dispatch_corrections(run, recovery, blocked, refreshed, held, approved)
    return blocked, _finish_review(run, refreshed, held, blocked, recovery.unresolved_events, previews)


def proposal_authority(item: dict[str, Any]) -> str:
    return "ttf" if item.get("ttf eligible") else "manual" if item["approve"] == "yes" else str(item["profile"])


def report_review_outcome(state: ReviewState, config: dict[str, Any], proposals: dict[str, Any],
                          held: set[str], uncertain: set[str]) -> None:
    codes = config["_codes"]
    if uncertain:
        codes.add("import_unconfirmed")
    for item in proposals.values():
        if item["source event"] in uncertain or not proposal_holds(item):
            continue
        if not item["actionable"]:
            code = "review_evidence"
        elif item["approve"] == "yes" or item.get("automatic eligible"):
            continue
        else:
            code = "review_approval"
        codes.add(code)
        log.warning("%s scope=%s reason=%s; held=1; inspect ACTIVITY_REVIEW_FILE; "
                    "resolve with unchanged eligible evidence and decision; independent imports continue",
                    code, item["source event"], code)


def process_review(state: ReviewState, settings: Settings, token: str,
                   events: dict[str, dict[str, Any]], *, account_id: str | None = None,
                   source_check: Callable[[], None] | None = None) -> ReviewResult:
    """One journalled path for manual, profile, migration and TTF corrections."""
    account = account_id or next((event["destination account"] for event in events.values()), "")
    context: dict[str, Any] = {"_settings": settings, "_token": token,
        "ghost_host": settings.ghost_host, "dry_run": settings.dry_run,
        "activity_reconciliation": settings.activity_reconciliation,
        "timezone": settings.timezone, "_codes": set(),
        "_outcome": {}, "_source_check": source_check}
    blocked, held = _process_review(state, context, events, {settings.bd_account_ref: account})
    counts = context["_outcome"].get("reconciliation", {})
    return ReviewResult(held, blocked, counts.get("corrected targets", 0),
                        counts.get("reference migrations", 0), context["_codes"], counts)
