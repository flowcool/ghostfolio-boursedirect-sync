"""Find review candidates and rebuild their evidence and eligibility."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import uuid4

from ghostfolio_boursedirect_sync import activity_reconciliation as reconciliation_rules
from ghostfolio_boursedirect_sync.ghostfolio import activity_is_active, identity_marker
from ghostfolio_boursedirect_sync.models import Activity, ReviewProposal, ReviewStatus
from ghostfolio_boursedirect_sync.review_codec import proposal_holds, proposal_key
from ghostfolio_boursedirect_sync.review_values import (
    NUMBERS,
    REPLACED,
    changed_fields,
    effective_currency,
    expected_row,
    fingerprint,
    instant,
    marker_of,
    numeric,
    plain,
    profile,
    replacement_comment,
    update_payload,
    values_of,
    wire_values,
)
from ghostfolio_boursedirect_sync.sync import legacy_notice_identity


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
                # Incomplete row evidence cannot qualify an automatic pair.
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


def _validate_proposal_bindings(previous: dict[str, ReviewProposal], accounts: dict[str, str],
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


class _OwnedActivityConflict(RuntimeError):
    """The exact source reference claims an incompatible activity."""


def _proposal_changes(row: dict[str, Any], event_id: str, event: dict[str, Any], reason: str,
                      occupied: list[Any], events: dict[str, dict[str, Any]],
                      migration_pairs: dict[tuple[str, str], dict[str, Any]],
                      manual_pairs: dict[tuple[str, str], str], timezone: str) -> _ProposalChanges | None:
    """Return no replacement when the matching activity already satisfies the event."""
    current: dict[str, Any] = {}
    proposed = {key: value for key, value in event["values"].items() if key in REPLACED}
    status, actionable = ReviewStatus.PENDING.value, True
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
            if reason == "exact reference":
                raise _OwnedActivityConflict("owned_activity_conflict")
            raise RuntimeError("Immutable activity fields or ISIN conflict")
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
    except _OwnedActivityConflict:
        raise
    except (RuntimeError, ValueError, OverflowError, UnicodeError) as exc:
        actionable, status = False, str(exc)
        changes = sorted(REPLACED) if not current else changes
    return _ProposalChanges(current, proposed, changes, diagnostics, status, actionable, ttf)


def _build_proposal(key: str, row: dict[str, Any], event_id: str, event: dict[str, Any], reason: str,
                    occupied: list[Any], previous: dict[str, ReviewProposal], replacement: _ProposalChanges,
                    automatic: dict[tuple[str, str], dict[str, Any]], reconciliation: str) -> ReviewProposal:
    current, proposed, changes = replacement.current, replacement.proposed, replacement.changes
    status, actionable = replacement.status, replacement.actionable
    binding = fingerprint([event, current, occupied])
    item: ReviewProposal = {"key": key, "source account": event["source account"], "source event": event_id,
            "destination account": event["destination account"], "activity id": row["id"],
            "match reason": reason, "current values": current, "proposed values": proposed,
            "changed fields": changes, "status": status, "approve": None,
            "actionable": actionable, "binding": binding, "review revision": uuid4().hex,
            "source evidence": plain({**event, "payload": wire_values(event["payload"])}),
            "diagnostic differences": replacement.diagnostics,
            "date context": "Full instants; proximity uses local calendar dates"}
    item["section"] = "reference_updates" if changes == ["comment"] else "activity_corrections"
    item["evidence level"] = "blocked" if not actionable else "exact" if reason == "exact reference" else "probable"
    item["execution path"] = "normal run"
    old = previous.get(key)
    if old:
        ignored = {"approve", "status", "review revision", *AUTOMATIC_FIELDS, *EVIDENCE_FIELDS, *REJECTION_FIELDS, *QUEUE_FIELDS}
        comparison = {k: v for k, v in old.items() if k not in ignored}
        if comparison == {k: v for k, v in item.items() if k not in ignored}:
            item["approve"] = old["approve"] if actionable else None
            item["review revision"] = old["review revision"]
        else:
            item["status"] = ReviewStatus.CHANGED_EVIDENCE.value if actionable else status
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
                         "status": ReviewStatus.REJECTED.value})
        else:
            item.update({"approve": None, "rejection cooldown": 1, "automatic eligible": False,
                         "status": ReviewStatus.CHANGED_ASSOCIATION.value})
    elif old and old.get("rejection cooldown"):
        # This blank candidate was published during the prior cycle.
        item["rejection cooldown"] = 0
    return item


def _discover_proposals(previous: dict[str, ReviewProposal], events: dict[str, dict[str, Any]],
                        rows: list[dict[str, Any]], reconciliation: str, timezone: str
                        ) -> tuple[dict[str, ReviewProposal], set[str], set[str]]:
    result: dict[str, ReviewProposal] = {}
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


def _retain_previous_proposals(result: dict[str, ReviewProposal], previous: dict[str, ReviewProposal],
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
            result[key] = {**old, "status": ReviewStatus.SOURCE_UNAVAILABLE.value, "actionable": False,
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
            result[key] = {**old, "status": ReviewStatus.TARGET_UNAVAILABLE.value, "actionable": False, "approve": None}
            if retained_row is None and old.get("rejected"):
                result[key].update({"status": ReviewStatus.REJECTED_TARGET_ABSENT.value, "approve": "reject"})
        elif old.get("rejected"):
            result[key] = {**old, "status": ReviewStatus.CHANGED_ASSOCIATION.value, "rejected": False,
                           "approve": None, "actionable": False, "automatic eligible": False}


def _set_proposal_eligibility(result: dict[str, ReviewProposal], previous: dict[str, ReviewProposal],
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


def refresh_proposals(previous: dict[str, ReviewProposal], events: dict[str, dict[str, Any]],
                      rows: list[dict[str, Any]], accounts: dict[str, str],
                      journal_bindings: set[tuple[str, str, str]] | None = None,
                      *, reconciliation: str = "off", timezone: str = "UTC"
                      ) -> tuple[dict[str, ReviewProposal], set[str]]:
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
