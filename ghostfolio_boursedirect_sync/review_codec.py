"""Encode and decode review documents, keeping decisions bound to their generation."""

from collections.abc import Mapping
from copy import deepcopy
from typing import Any, cast

from ghostfolio_boursedirect_sync.models import (
    ReviewDocument,
    ReviewProposal,
    ReviewStatus,
)
from ghostfolio_boursedirect_sync.review_values import NUMBERS, fingerprint


def validate_document(document: Mapping[str, Any], collection: str) -> None:
    if (set(document) != {"version", collection} or type(document["version"]) is not int
            or document["version"] != 1 or not isinstance(document[collection], dict)):
        raise RuntimeError("Invalid review document schema")
    if any(not isinstance(key, str) or not isinstance(row, dict)
           for key, row in document[collection].items()):
        raise RuntimeError("Invalid keyed review records")


SECTIONS = ("reference_updates", "activity_corrections")


def proposal_key(event: str, destination: str, activity: str, execution: str = "normal run") -> str:
    return fingerprint([event, destination, activity, execution])


def qualify_proposals(proposals: dict[str, ReviewProposal]) -> ReviewDocument:
    result: dict[str, ReviewProposal] = {}
    for item in proposals.values():
        key = proposal_key(item["source event"], item["destination account"], item["activity id"],
                           item.get("execution path", "normal run"))
        if key in result:
            raise RuntimeError("Duplicate execution-path review key")
        result[key] = {**item, "key": key, "approve": None}
    return {"version": 1, "proposals": result}


def decode_review(document: dict[str, Any], evidence: dict[str, Any] | None = None) -> ReviewDocument:
    """Read all public versions; keep the existing journal and internal map."""
    if document.get("version") == 3:
        return decode_compact(document, evidence)
    if type(document.get("version")) is int and document["version"] == 1:
        validate_document(document, "proposals")
        result = cast(ReviewDocument, deepcopy(document))
        for item in result["proposals"].values():
            item["approve"] = None
        return qualify_proposals(result["proposals"])
    if (set(document) != {"version", *SECTIONS}
            or type(document.get("version")) is not int or document["version"] != 2):
        raise RuntimeError("Invalid review document schema")
    proposals: dict[str, ReviewProposal] = {}
    for section in SECTIONS:
        records = document[section]
        if not isinstance(records, dict):
            raise RuntimeError("Invalid keyed review section")
        for key, item in records.items():
            if (not isinstance(key, str) or not isinstance(item, dict)
                    or key in proposals or item.get("section") != section):
                raise RuntimeError("Duplicate or misplaced review proposal")
            proposals[key] = {**item, "approve": None}
    return qualify_proposals(proposals)


def encode_review(document: ReviewDocument) -> dict[str, Any]:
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


def decode_compact(document: dict[str, Any], evidence: dict[str, Any] | None) -> ReviewDocument:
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
    result = cast(ReviewDocument, deepcopy(evidence["current"]["document"]))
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


def proposal_holds(item: ReviewProposal) -> bool:
    if not item.get("rejected"):
        return True
    if item.get("recognized claim") or item["status"] == ReviewStatus.SOURCE_UNAVAILABLE.value:
        return True
    return item["status"] not in (ReviewStatus.REJECTED.value, ReviewStatus.REJECTED_TARGET_ABSENT.value)
