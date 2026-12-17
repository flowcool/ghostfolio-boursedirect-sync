"""Select and execute reviewed corrections with durable recovery and exact readback."""

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any, TypedDict

from ghostfolio_boursedirect_sync import activity_reconciliation as reconciliation_rules
from ghostfolio_boursedirect_sync import ghostfolio
from ghostfolio_boursedirect_sync.ghostfolio import activity_is_active
from ghostfolio_boursedirect_sync.models import (
    ReviewJournalEntry,
    ReviewProposal,
    ReviewResult,
    ReviewState,
    ReviewStatus,
    Settings,
)
from ghostfolio_boursedirect_sync.review_codec import proposal_holds, proposal_key
from ghostfolio_boursedirect_sync.review_files import (
    assert_unchanged,
    publish_journal,
    publish_review,
)
from ghostfolio_boursedirect_sync.review_matching import refresh_proposals
from ghostfolio_boursedirect_sync.review_values import (
    NUMBERS,
    REPLACED,
    changed_fields,
    expected_row,
    fingerprint,
    instant,
    marker_of,
    plain,
    row_matches,
    update_payload,
    values_of,
    wire_values,
)

log = logging.getLogger("ghostfolio_boursedirect_sync.activity_review")


class _ReviewContext(TypedDict):
    _settings: Settings
    _token: str
    ghost_host: str
    dry_run: bool
    activity_reconciliation: str
    timezone: str
    _codes: set[str]
    _outcome: dict[str, dict[str, int]]
    _source_check: Callable[[], None] | None


def approved_proposals(proposals: dict[str, ReviewProposal]) -> list[ReviewProposal]:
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


def selected_proposals(proposals: dict[str, ReviewProposal]) -> list[ReviewProposal]:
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
            item["status"] = ReviewStatus.COMPETING.value
            log.warning("Review pair held for activity %s; competing candidates", item["activity id"])
        else:
            unique.append(item)
    # Association ambiguity holds related events. Only uncertain requests hold
    # every financial write in the account.
    return unique


# IBKR 23cb762 activity-correction-review: qualified uncapped sequential budget.
# Exact candidate acceptance must qualify this delay in both native BD labs.
CORRECTION_DELAY_SECONDS = 150.0
RECOVERY_WAITS = (0, 2, 5, 10)


def snapshot_rows(config: _ReviewContext, *, retry_transport: bool = True) -> list[dict[str, Any]]:
    index = ghostfolio.read_activities(config["_settings"], config["_token"], retry_transport)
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


def recovery_read(config: _ReviewContext, entry: ReviewJournalEntry) -> tuple[bool, dict[str, Any] | None]:
    observed = None
    for wait in RECOVERY_WAITS:
        if wait:
            time.sleep(wait)
        try:
            # This confirmation loop already has three retries.
            rows = snapshot_rows(config, retry_transport=False)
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
            # A failed read or comparison after a PUT cannot settle the intent.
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


def validate_journal(state: ReviewState, config: _ReviewContext) -> None:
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
    config: _ReviewContext = dataclass_field(repr=False)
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


def _count_completed(run: _ReviewRun, entry: ReviewJournalEntry) -> None:
    counts, corrected_targets = run.counts, run.corrected_targets
    counts["manually corrected" if entry.get("authority", "manual") == "manual" else "automatically corrected"] += 1
    corrected_targets.add(entry["activity id"])
    counts["corrected targets"] = len(corrected_targets)
    if changed_fields(entry["before"], entry["after"]) == ["comment"]:
        counts["reference migrations"] += 1


def _publish_proposals(run: _ReviewRun, proposals: dict[str, ReviewProposal]) -> None:
    publish_review(run.state, {"version": 1, "proposals": proposals, "consistent": run.consistent,
        "groups": reconciliation_rules.group_diagnosis(run.events, proposals),
        "summary": {"profile": run.config.get("activity_reconciliation", "off"),
                    "simulation": run.simulated, "outcomes": dict(run.counts),
                    "queue estimate": "Current eligible inventory; later runs revalidate; no completion promise"}})


def _refresh_review(run: _ReviewRun, previous: dict[str, ReviewProposal],
                    current_rows: list[dict[str, Any]]) -> tuple[dict[str, ReviewProposal], set[str]]:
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


def _prepare_review_queue(run: _ReviewRun, recovery: _ReviewRecovery, original: dict[str, ReviewProposal],
                          rows: list[dict[str, Any]]) -> tuple[dict[str, ReviewProposal], set[str], list[ReviewProposal]]:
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
            refreshed[key] = {**old, "status": ReviewStatus.UNRESOLVED.value}
    for position, item in enumerate(sorted(approved, key=lambda item: (item.get("first eligible") or "", item["key"])), 1):
        item["queue position"] = position
        item["remaining eligible runs"] = 1
    _publish_proposals(run, refreshed)
    return refreshed, held, approved


def _send_correction(run: _ReviewRun, item: ReviewProposal, current: ReviewProposal,
                     row: dict[str, Any], payload: dict[str, Any], after: dict[str, Any],
                     request_key: str) -> bool:
    state, config = run.state, run.config
    account = item["destination account"]
    source_check = config.get("_source_check")
    if source_check is not None:
        source_check()
    entry: ReviewJournalEntry = {"review revision": current["review revision"], "proposal key": item["key"], "source event": item["source event"], "destination account": account,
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
                          refreshed: dict[str, ReviewProposal], held: set[str], approved: list[ReviewProposal]
                          ) -> tuple[dict[str, ReviewProposal], set[str], set[str]]:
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
            item["status"] = ReviewStatus.WOULD_CORRECT.value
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


def _finish_review(run: _ReviewRun, refreshed: dict[str, ReviewProposal], held: set[str], blocked: set[str],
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
            item["status"] = ReviewStatus.DEFERRED.value
    _publish_proposals(run, refreshed)
    outcome = config.get("_outcome")
    if outcome is not None:
        outcome["reconciliation"] = dict(counts)
    held = {item["source event"] for item in refreshed.values() if proposal_holds(item)} | unresolved_events | held
    pending = {entry["source event"] for entry in state["journal"]["entries"].values()
               if entry["status"] != "confirmed"}
    report_review_outcome(state, config, refreshed, held, pending)
    return held


def _process_review(state: ReviewState, config: _ReviewContext, events: dict[str, dict[str, Any]],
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


def proposal_authority(item: ReviewProposal) -> str:
    return "ttf" if item.get("ttf eligible") else "manual" if item["approve"] == "yes" else str(item["profile"])


def report_review_outcome(state: ReviewState, config: _ReviewContext, proposals: dict[str, ReviewProposal],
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
    context: _ReviewContext = {"_settings": settings, "_token": token,
        "ghost_host": settings.ghost_host, "dry_run": settings.dry_run,
        "activity_reconciliation": settings.activity_reconciliation,
        "timezone": settings.timezone, "_codes": set(),
        "_outcome": {}, "_source_check": source_check}
    blocked, held = _process_review(state, context, events, {settings.bd_account_ref: account})
    counts = context["_outcome"].get("reconciliation", {})
    return ReviewResult(held, blocked, counts.get("corrected targets", 0),
                        counts.get("reference migrations", 0), context["_codes"], counts)
