"""One simulated notice run; pinned ibkr ghostfolio.py:459 supplies the log format."""

import json
import logging
import os
import re
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import TypedDict

from ghostfolio_boursedirect_sync import (
    action_notifications,
    cash,
    config,
    ghostfolio,
    notice_coverage,
    notice_source,
    notices,
    notify,
    outcome,
    paperless,
    review_codec,
    review_executor,
    review_files,
    review_matching,
    review_values,
    statements,
    sync,
)
from ghostfolio_boursedirect_sync.models import (
    Activity,
    ActivityIndex,
    DocumentReference,
    Notice,
    ReviewState,
    Selection,
    Settings,
    Source,
    Statement,
    Trade,
)

log = logging.getLogger(__name__)
CAPITAL_REPAYMENT_ALERT = Decimal("10.00")


class RunSummary(TypedDict):
    # Keep partial counts and the review lock available if a phase raises.
    document_id: DocumentReference | None
    created: int
    simulated: bool | None
    proposals: int | None
    held: set[str]
    review_counts: dict[str, int]
    review_disabled: bool
    corrected: int
    other_accounts: int
    unreadable: int
    duplicates: int
    excluded_rows: int
    excluded_documents: int
    cash_result: str
    cash_started: bool
    review_state: ReviewState | None


@dataclass(frozen=True)
class RunState:
    settings: Settings
    summary: RunSummary
    errors: set[str]
    actions: dict[str, set[str]]


@dataclass(frozen=True)
class ParsedSource:
    matching: list[tuple[DocumentReference, Notice]]
    evidence: list[dict[str, int | str]]
    blocking_unreadable: int
    cash_statements: list[Statement]
    cash_notices: list[Notice]
    cash_incomplete: bool
    unverified_cash_dates: list[date | None]


@dataclass(frozen=True)
class RankedSource:
    trades: list[tuple[DocumentReference, Trade, str, int]]
    blocked: set[str]
    historical_blocked: set[str]
    has_stops: bool


@dataclass(frozen=True)
class ResolvedActivities:
    token: str = field(repr=False)
    account_id: str
    existing: ActivityIndex
    unique: dict[str, Activity]
    documents: dict[str, DocumentReference]
    source_documents: dict[str, set[DocumentReference]]
    source_duplicates: int
    unresolved: set[str]
    blocking_unresolved: set[str]


def _acquire_source(settings: Settings) -> tuple[dict[str, str], Source]:
    log.info("Activity comparison TZ=%s; must match the Ghostfolio server TZ",
             settings.timezone or "UTC")
    level = os.environ.get("LOG_LEVEL", "INFO")
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise RuntimeError("invalid_configuration LOG_LEVEL")
    if settings.dry_run:
        log.info("DRY RUN")
    mapping = sync.load_mapping(settings.mapping_file)
    acquired = notice_source.acquire(settings)
    if acquired.snapshot is not None:
        log.info("Folder source: source_files=%s distinct_documents=%s ignored_entries=%s",
                 acquired.snapshot.files, len(acquired.documents), acquired.snapshot.ignored)
    return mapping, acquired


def _parse_source(run: RunState, acquired: Source) -> ParsedSource:
    settings, summary, errors = run.settings, run.summary, run.errors
    cutoff = settings.import_create_from
    blocking_unreadable = 0
    recognized_statements = 0
    other_statements = 0
    cash_incomplete = False
    unverified_cash_dates: list[date | None] = []
    cash_statements: list[Statement] = []
    cash_notices: list[Notice] = []
    matching: list[tuple[DocumentReference, Notice]] = []
    source: list[dict[str, int | str]] = []
    for document in acquired.documents:
        document_id = document.reference
        summary["document_id"] = document_id
        source.append({"id": document_id, "sha256": document.digest})
        # IBKR app.py:564-573 isolates source failures; BD keeps readable previews.
        try:
            if document.code or document.pdf is None:
                raise RuntimeError(document.code or "notice_unreadable")
            text = notices.extract_text(document.pdf)
            if statements.is_statement(text):
                recognized_statements += 1
                if settings.cash_balance and not settings.notice_coverage:
                    try:
                        if statements.account_ref(text) != settings.bd_account_ref:
                            other_statements += 1
                        else:
                            cash_statements.append(statements.parse_text(text))
                    except RuntimeError:
                        cash_incomplete = True
                        log.warning("Cash: statement_position=%s; statement validation failed",
                                    recognized_statements)
                continue
            notice = notices.parse_text(text)
        except RuntimeError as exc:
            summary["unreadable"] += 1
            unverified_cash_dates.append(None)
            reason = (" reason=missing_isin" if isinstance(exc, notices.NoticeUnreadable)
                      and exc.notice_reason == "missing_isin" else "")
            if cutoff and isinstance(document_id, int) and str(exc) == "notice_unreadable":
                day = paperless.document_date(settings, document_id)
                unverified_cash_dates[-1] = day
                if day is not None and day < cutoff:
                    summary["excluded_documents"] += 1
                    if settings.notice_coverage:
                        errors.add("notice_unreadable")
                    log.warning("Historical unreadable notice: document=%s code=notice_unreadable date=%s; "
                             "excluded from normal writes; coverage incomplete%s", document_id, day, reason)
                    continue
            message = outcome.redacted_failure(exc)
            errors.add(message.split()[0])
            log.error("%s document=%s%s", message, document_id, reason)
            blocking_unreadable += 1
            continue
        if notice.account_ref != settings.bd_account_ref:
            summary["other_accounts"] += 1
            continue
        cash_notices.append(notice)
        if cutoff:
            summary["excluded_rows"] += document.copies * sum(t.date < cutoff for t in notice.trades)
            if ((notice.trades or notice.stops) and all(t.date < cutoff for t in notice.trades)
                    and all(s.date is not None and s.date < cutoff for s in notice.stops)):
                summary["excluded_documents"] += document.copies
        original_ttf = notice.ttf_rows
        notice, failed_ttf = sync.attribute_ttf_rows(notice)
        if failed_ttf:
            if (cutoff and not settings.notice_coverage
                    and all(t.date < cutoff for t in original_ttf if t.isin in failed_ttf)):
                log.warning("Historical TTF attribution failed: document=%s; affected historical BUYs dropped; not reviewed", document_id)
            else:
                errors.add("ttf_attribution_failed")
                log.error("ttf_attribution_failed document=%s", document_id)
        if notice.custody_fees:
            log.info("custody_fee_ignored document=%s rows=%s", document_id, notice.custody_fees)
        if notice.inferred_brokerages:
            log.info("brokerage_zero_inferred document=%s rows=%s", document_id, notice.inferred_brokerages)
        if notice.trades or notice.stops or settings.notice_coverage:
            matching.append((document_id, notice))
    log.info("Account statements: recognized=%s", recognized_statements)
    if settings.cash_balance and not settings.notice_coverage:
        log.info("Account statements: other_account_statements=%s", other_statements)
    return ParsedSource(matching, source, blocking_unreadable, cash_statements,
                        cash_notices, cash_incomplete, unverified_cash_dates)


def _apply_stops(run: RunState, acquired: Source, parsed: ParsedSource) -> RankedSource:
    settings, errors = run.settings, run.errors
    cutoff = settings.import_create_from
    matching = parsed.matching
    # IBKR app.py:203-208 filters rejected securities before dispatch.
    # BD stops span all selected notices, regardless of their read order.
    waivable_stops = any(s.code != "amount_check_failed" for _, n in matching for s in n.stops)
    done = paperless.done_document_ids(settings) if not settings.notice_dir and waivable_stops else set()
    waivers = set(settings.notice_waivers)
    if settings.notice_dir:
        known = {d.reference for d in acquired.documents}
        log.info("Folder waivers: unknown_waiver_digests=%s",
                 len({digest for digest, _ in waivers} - known))
    blocked: set[str] = set()
    historical_blocked: set[str] = set()
    invalid_amounts: set[tuple[DocumentReference, str | None]] = set()
    has_stops = False
    for document_id, notice in matching:
        run.summary["document_id"] = document_id
        for stop in notice.stops:
            if stop.code == "amount_check_failed":
                invalid_amounts.add((document_id, stop.isin))
                parsed.unverified_cash_dates.append(stop.date)
            elif document_id in done or (str(document_id), stop.code) in waivers:
                continue
            elif cutoff and stop.date is not None and stop.date < cutoff and not settings.notice_coverage:
                log.warning("Historical unsupported row: code=%s document=%s date=%s", stop.code, document_id, stop.date)
                if stop.isin is not None:
                    historical_blocked.add(stop.isin)
                continue
            log.error("%s document=%s", stop.code, document_id)
            errors.add(stop.code)
            has_stops = True
            if stop.isin is not None and stop.code != "amount_check_failed":
                blocked.add(stop.isin)
    ranked = [(document_id, trade, namespace, rank) for document_id, notice in matching
              for trade, namespace, rank in sync.ranked_trades(notice)
              if (document_id, trade.isin) not in invalid_amounts]
    return RankedSource(ranked, blocked, historical_blocked, has_stops)


def _resolve_activities(run: RunState, acquired: Source, parsed: ParsedSource,
                        ranked: RankedSource, mapping: dict[str, str]) -> ResolvedActivities:
    settings, errors = run.settings, run.errors
    cutoff = settings.import_create_from
    matching = parsed.matching
    run.summary["document_id"] = None
    # As in IBKR app.py:151, acquire and check source input before target lookup.
    token = ghostfolio.exchange_token(settings)
    account_id = ghostfolio.find_account(settings, token)
    existing = ghostfolio.read_activities(settings, token)
    # IBKR sync.py:92 gives explicit mappings priority. The approved BD
    # adaptation replaces the broker-symbol fallback with an ISIN lookup.
    unresolved: set[str] = set()
    blocking_unresolved: set[str] = set()
    current_isins = {t.isin for _, n in matching for t in n.trades if not cutoff or t.date >= cutoff}
    needed_isins = {t.isin for _, t, _, _ in ranked.trades
                    if not cutoff or t.date >= cutoff or settings.activity_review_file or settings.notice_coverage}
    if settings.notice_coverage:
        needed_isins.update(t.isin for _, n in matching for t in n.trades)
    for isin in sorted(needed_isins):
        if isin in mapping or (isin in ranked.blocked and not settings.notice_coverage):
            continue
        symbol = ghostfolio.lookup_symbol(settings, token, isin)
        if symbol is None:
            unresolved.add(isin)
            if isin in current_isins or settings.notice_coverage:
                blocking_unresolved.add(isin)
                errors.add("unresolved_security")
                # Pinned IBKR app.py:580: one mapping hint per ISIN.
                log.error("unresolved_security isin=%s symbol_mapping: '%s: <yahoo ticker>'", isin, isin)
            else:
                log.warning("Historical unresolved security: isin=%s; no creation; inspect mapping for review", isin)
        else:
            mapping[isin] = symbol
    candidates: list[Activity] = []
    documents: dict[str, DocumentReference] = {}
    source_documents: dict[str, set[DocumentReference]] = {}
    for document_id, trade, namespace, rank in ranked.trades:
        run.summary["document_id"] = document_id
        if (trade.isin not in mapping or trade.isin in unresolved or trade.isin in ranked.blocked
                or (cutoff and trade.date < cutoff and trade.isin in ranked.historical_blocked)
                or (cutoff and trade.date < cutoff and not settings.activity_review_file)):
            continue
        activity = sync.activity(trade, mapping, account_id, settings.bd_account_ref, namespace, rank)
        marker = ghostfolio.identity_marker(activity.comment)
        candidates.append(activity)
        documents.setdefault(marker, document_id)
        source_documents.setdefault(marker, set()).add(document_id)
    # Resolve source copies before review. Conflicting identical identities fail closed.
    unique: dict[str, Activity] = {}
    for candidate in candidates:
        marker = ghostfolio.identity_marker(candidate.comment)
        previous = unique.get(marker)
        if previous is not None and previous != candidate:
            raise RuntimeError("owned_activity_conflict")
        if previous is not None and previous.legacy != candidate.legacy:
            candidate = replace(candidate, legacy=None)
        unique[marker] = candidate
    source_duplicates = len(candidates) - len(unique)
    log.debug("LAB_EVIDENCE %s", json.dumps({"kind": "source", "value": parsed.evidence}))
    notice_source.verify(settings, acquired)
    return ResolvedActivities(token, account_id, existing, unique, documents, source_documents,
                              source_duplicates, unresolved, blocking_unresolved)


def _review_activities(run: RunState, acquired: Source, parsed: ParsedSource,
                       resolved: ResolvedActivities) -> ActivityIndex:
    settings, summary, errors, actions = run.settings, run.summary, run.errors, run.actions
    unique, existing = resolved.unique, resolved.existing
    token, account_id = resolved.token, resolved.account_id
    held = summary["held"]
    if settings.activity_review_file and not parsed.blocking_unreadable:
        try:
            review_state = review_files.open_review(
                settings.activity_review_file, [p for p in (settings.mapping_file, settings.notice_dir,
                    settings.notice_waiver_file) if p])
            summary["review_state"] = review_state
            evidence = {marker: [entry for entry in parsed.evidence if entry["id"] in resolved.source_documents[marker]]
                        for marker in unique}
            events = review_matching.source_events(list(unique.values()), settings.bd_account_ref, evidence)
            result = review_executor.process_review(review_state, settings, token, events, account_id=account_id,
                                                    source_check=lambda: notice_source.verify(settings, acquired))
            errors.update(result.codes)
            held = result.held
            summary["held"] = held
            summary["corrected"] = result.corrected
            summary["review_counts"] = result.counts
            for item in review_state["document"]["proposals"].values():
                if not review_codec.proposal_holds(item):
                    continue
                if not item["actionable"]:
                    actions.setdefault("review_evidence", set()).add(item["source event"])
                elif item["approve"] != "yes" and not item.get("automatic eligible"):
                    actions.setdefault("review_approval", set()).add(item["source event"])
            if result.blocked_accounts:
                raise RuntimeError("import_unconfirmed")
            # Corrections can change holdings context. Never select imports on stale evidence.
            if result.corrected:
                existing = ghostfolio.read_activities(settings, token)
        except ghostfolio.GhostfolioAccessError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            code = outcome.redacted_failure(exc).split()[0]
            if code not in ("import_unconfirmed", "activities_unavailable", "invalid_identity", "owned_activity_conflict",
                            "notice_source_unavailable", "notice_unreadable"):
                code = "review_unavailable"
            raise RuntimeError(code) from None
    elif not settings.activity_review_file:
        events = review_matching.source_events(list(unique.values()), settings.bd_account_ref, {})
        manual_held = review_matching.manual_history_holds(
            events, list(existing.raw_rows), settings.timezone or "UTC")
        held.update(manual_held)
        if manual_held:
            errors.add("review_evidence")
            actions.setdefault("review_evidence", set()).update(manual_held)
        for marker, candidate in unique.items():
            if sync.ttf_correction_matches(candidate, existing):
                held.add(marker)
                errors.add("review_evidence")
                actions.setdefault("review_evidence", set()).add(marker)
                log.warning("review_evidence scope=%s; BUY held; configure ACTIVITY_REVIEW_FILE "
                            "to retain correction evidence; independent imports continue", marker)
    for marker, candidate in unique.items():
        if sync.unresolved_alias_rows(candidate, existing):
            held.add(marker)
            errors.add("review_evidence")
            actions.setdefault("review_evidence", set()).add(marker)
            log.warning("review_evidence scope=%s; unverified symbol association; inspect mapping; no write", marker)
    return existing


def _select_activities(run: RunState, parsed: ParsedSource, ranked: RankedSource,
                       resolved: ResolvedActivities, existing: ActivityIndex) -> tuple[Selection, bool, bool]:
    settings, summary, errors, actions = run.settings, run.summary, run.errors, run.actions
    cutoff = settings.import_create_from
    held, unique = summary["held"], resolved.unique
    eligible = [candidate for marker, candidate in unique.items() if marker not in held
                and (not cutoff or review_values.instant(candidate.date).date() >= cutoff)]
    selected = sync.select_account_activities(eligible, existing, current_markers=unique.keys())
    summary["proposals"] = len(selected.activities)
    summary["duplicates"] = selected.duplicates + resolved.source_duplicates
    # Pinned IBKR ibkr.py:127 and ghostfolio.py:459 expose native DEBUG evidence.
    # BD binds originals instead of a Flex window; decimal strings stay exact.
    preview: list[dict[str, object]] = [{"accountId": a.account_id, "symbol": a.symbol, "date": a.date,
         "quantity": str(a.quantity), "unitPrice": str(a.unit_price), "fee": str(a.fee),
         "currency": a.currency, "type": a.type, "dataSource": a.data_source,
         "comment": a.comment} for a in selected.activities]
    log.debug("LAB_EVIDENCE %s", json.dumps({"kind": "preview", "value": preview}))
    for code in selected.errors:
        errors.add(code)
        log.error("%s", code)
    for activity in selected.activities:
        if (activity.unit_price > CAPITAL_REPAYMENT_ALERT
                and activity.comment.partition("\n\n")[2] == notices.CAPITAL_REPAYMENT_LABEL):
            reason = "capital_repayment_review"
            errors.add(reason)
            actions.setdefault(reason, set()).add(ghostfolio.identity_marker(activity.comment))
        log.info(
                "%s document=%s date=%s type=%s symbol=%s quantity=%s "
                "unitPrice=%s fee=%s currency=%s accountId=%s dataSource=%s comment=%s",
                "[DRY RUN]" if settings.dry_run else "IMPORT",
                resolved.documents[ghostfolio.identity_marker(activity.comment)], activity.date, activity.type, activity.symbol,
                activity.quantity, activity.unit_price, activity.fee, activity.currency,
                activity.account_id, activity.data_source, activity.comment,
        )
    has_errors = bool(selected.errors or parsed.blocking_unreadable > 0 or resolved.blocking_unresolved or ranked.has_stops
                      or "ttf_attribution_failed" in errors
                      or "owned_activity_conflict" in errors)
    activity_blocking = (has_errors if settings.dry_run else
                         parsed.blocking_unreadable > 0 or (has_errors and not selected.activities))
    return selected, has_errors, activity_blocking


def _check_cash_evidence(parsed: ParsedSource, errors: set[str]) -> date | None:
    latest_closing = max((s.closing_date for s in parsed.cash_statements), default=None)
    if latest_closing is not None:
        unaccounted = cash.unaccounted_rows(parsed.cash_notices, latest_closing)
        if unaccounted:
            errors.add("cash_unavailable")
            log.warning("cash_unavailable: unaccounted rows after statement closing; closing=%s rows=%s",
                        latest_closing, unaccounted)
    return latest_closing


def _write_activities(run: RunState, acquired: Source, token: str,
                      selected: Selection, activity_blocking: bool) -> None:
    settings = run.settings
    if not activity_blocking and not settings.dry_run:
        # Corrections have exact readback before ordinary additive imports.
        for activity in selected.activities:
            notice_source.verify(settings, acquired)
            ghostfolio.import_activities(settings, token, [activity])
            run.summary["created"] += 1


def _sync_cash(run: RunState, acquired: Source, parsed: ParsedSource,
               resolved: ResolvedActivities, latest_closing: date | None) -> str:
    settings, errors, actions = run.settings, run.errors, run.actions
    # IBKR ghostfolio.py:651: independent, single account cash phase.
    # Run after activity confirmation; never resend an uncertain account PUT.
    cash_blocking_codes = errors | {code for code, events in actions.items() if events}
    if settings.cash_balance and not cash_blocking_codes:
        run.summary["cash_started"] = True
        run.summary["document_id"] = None
        cash_stage = "source evidence"
        try:
            if parsed.cash_incomplete or any(day is None or latest_closing is None or day >= latest_closing
                                      for day in parsed.unverified_cash_dates):
                raise RuntimeError("cash_unavailable")
            cash_stage = "statement and notice calculation"
            balance = cash.calculate(parsed.cash_statements, parsed.cash_notices, settings.bd_account_ref)
            log.info("Cash: statement=%s later_notices=%s proposed=%s EUR",
                     balance.closing_date, balance.notices, balance.amount)
            cash_stage = "source verification"
            notice_source.verify(settings, acquired)
            cash_stage = "account update or readback"
            return ghostfolio.update_cash_balance(settings, resolved.token, resolved.account_id, balance.amount)
        except ghostfolio.GhostfolioAccessError:
            log.warning("Cash: %s failed", cash_stage)
            raise
        except RuntimeError:
            errors.add("cash_unavailable")
            log.warning("cash_unavailable: %s failed", cash_stage)
    elif settings.cash_balance and "cash_unavailable" not in cash_blocking_codes:
        safe_codes = cash_blocking_codes & (outcome.FAILURE_CODES | outcome.ACTION_INSTRUCTIONS.keys())
        log.info("Cash blocked: %s", ", ".join(sorted(safe_codes)) or "run requires user action")
    return run.summary["cash_result"]


def _summarize_selection(run: RunState, selected: Selection, has_errors: bool, activity_blocking: bool) -> int:
    settings, summary = run.settings, run.summary
    other_accounts, unreadable = summary["other_accounts"], summary["unreadable"]
    if activity_blocking:
        log.info("Summary: simulated=%s duplicates=%s other_account_notices=%s unreadable_notices=%s created=0",
                 len(selected.activities) if settings.dry_run else 0, selected.duplicates, other_accounts, unreadable)
        return 1
    if settings.dry_run:
        log.info("Summary: simulated=%s duplicates=%s corrections=%s other_account_notices=%s unreadable_notices=%s created=0",
                 len(selected.activities), summary["duplicates"], summary["review_counts"].get("would correct", 0), other_accounts, unreadable)
        return 0
    log.info("Summary: simulated=0 duplicates=%s corrections=%s other_account_notices=%s unreadable_notices=%s created=%s",
             summary["duplicates"], summary["corrected"], other_accounts, unreadable, summary["created"])
    return int(has_errors)


def _summarize_failure(summary: RunSummary, errors: set[str], exc: Exception) -> None:
    # Pinned IBKR app.main catches unforeseen failures. Keep confirmed counts
    # here and omit unexpected exception text, which can contain credentials.
    message = outcome.redacted_failure(exc)
    errors.add(message.split()[0])
    if summary["document_id"] is None:
        log.error("%s", message)
    else:
        log.error("%s document=%s", message, summary["document_id"])
    if summary["cash_result"] == "unavailable" and not summary["cash_started"] and "cash_unavailable" not in errors:
        log.info("Cash phase not attempted: activity phase did not complete")
    if os.environ.get("NOTICE_COVERAGE") == "1" and message in ("notice_source_unavailable", "notice_unreadable"):
        log.error("Notice coverage: incomplete=True; source acquisition failed")
    log.info("Summary: simulated=0 duplicates=%s corrections=%s other_account_notices=%s unreadable_notices=%s created=%s",
             summary["duplicates"], summary["corrected"], summary["other_accounts"], summary["unreadable"], summary["created"])


def _log_final_evidence(summary: RunSummary) -> None:
    simulated, proposals, held = summary["simulated"], summary["proposals"], summary["held"]
    review_counts, review_disabled = summary["review_counts"], summary["review_disabled"]
    outcome.log_account_evidence(
        simulated=simulated, accepted=proposals if simulated else summary["created"] if proposals is not None else None,
        duplicates=summary["duplicates"] if proposals is not None else None,
        held=len(held) if proposals is not None else None, reconciliation=review_counts, cash=summary["cash_result"],
        review_disabled=review_disabled)
    log.info("Creation cut-off summary: excluded_rows=%s excluded_documents=%s",
             summary["excluded_rows"], summary["excluded_documents"])
    if review_counts:
        log.info("Review summary: conforming=%s corrections=%s migrations=%s held=%s deferred=%s "
                 "would_correct=%s counts_available=True counts_can_overlap=yes",
                 review_counts.get("already consistent", 0), summary["corrected"],
                 review_counts.get("reference migrations", 0), len(held),
                 review_counts.get("automatic work deferred", 0), review_counts.get("would correct", 0))
    else:
        log.info("Review summary: %s", "disabled" if review_disabled else "unavailable")
    review_state = summary["review_state"]
    if review_state is not None:
        review_files.close_review(review_state)


def run_sync(errors: set[str], *, invalid_schedule: bool = False,
             actions: dict[str, set[str]] | None = None) -> int:
    actions = {} if actions is None else actions
    summary = RunSummary(
        document_id=None, created=0, simulated=None, proposals=None, held=set(), review_counts={},
        review_disabled=False, corrected=0, other_accounts=0, unreadable=0, duplicates=0,
        excluded_rows=0, excluded_documents=0, cash_result="not managed", cash_started=False, review_state=None,
    )
    try:
        if invalid_schedule:
            raise RuntimeError("invalid_configuration CRON")
        settings = config.load()
        summary["review_disabled"] = settings.activity_reconciliation == "off" and not settings.activity_review_file
        if settings.cash_balance and not settings.notice_coverage:
            summary["cash_result"] = "unavailable"
        summary["simulated"] = settings.dry_run
        run = RunState(settings, summary, errors, actions)
        mapping, acquired = _acquire_source(settings)
        parsed = _parse_source(run, acquired)
        ranked = _apply_stops(run, acquired, parsed)
        if (not any(t.isin not in ranked.blocked for _, t, _, _ in ranked.trades)
                and not settings.activity_review_file and not settings.notice_coverage and not settings.cash_balance):
            log.info("Summary: simulated=0 duplicates=0 other_account_notices=%s "
                     "unreadable_notices=%s created=0", summary["other_accounts"], summary["unreadable"])
            return int(parsed.blocking_unreadable > 0 or bool(errors))
        resolved = _resolve_activities(run, acquired, parsed, ranked, mapping)
        if settings.notice_coverage:
            unreadable = summary["unreadable"]
            notice_coverage.report(parsed.matching, mapping, resolved.account_id, resolved.existing, errors, actions,
                                   settings.timezone or "UTC", incomplete=bool(unreadable or resolved.unresolved
                                   or "ttf_attribution_failed" in errors), unreadable=unreadable)
            return int(bool(errors & outcome.FAILURE_CODES))
        existing = _review_activities(run, acquired, parsed, resolved)
        selected, has_errors, activity_blocking = _select_activities(run, parsed, ranked, resolved, existing)
        latest_closing = _check_cash_evidence(parsed, errors)
        _write_activities(run, acquired, resolved.token, selected, activity_blocking)
        summary["cash_result"] = _sync_cash(run, acquired, parsed, resolved, latest_closing)
        return _summarize_selection(run, selected, has_errors, activity_blocking)
    except Exception as exc:
        _summarize_failure(summary, errors, exc)
        return 1
    finally:
        _log_final_evidence(summary)


def main(*, invalid_schedule: bool = False) -> int:
    """Finalize once, including simulation (IBKR app.py:584)."""
    # IBKR f9a2b11 app.py:962-969 and 798-808.
    revision = os.environ.get("APP_REVISION", "")
    commit = revision[:12] if re.fullmatch(r"[0-9a-f]{40}", revision) else "unknown"
    log.info("ghostfolio-boursedirect-sync version %s — commit %s",
             os.environ.get("APP_VERSION") or "dev", commit)
    if not os.environ.get("DRY_RUN", "").strip():
        log.warning("DRY_RUN not set: simulation, nothing written")
    errors: set[str] = set()
    actions: dict[str, set[str]] = {}
    code = run_sync(errors, invalid_schedule=invalid_schedule, actions=actions)
    code = int(bool(code or errors & outcome.FAILURE_CODES))
    outcome.log_operational_result(errors, code)
    for reason in errors & outcome.ACTION_INSTRUCTIONS.keys():
        if reason not in actions:
            actions[reason] = {reason}
    protected = [Path(value) for value in (os.environ.get("MAPPING_FILE", ""),
                 os.environ.get("ACTIVITY_REVIEW_FILE", ""), os.environ.get("NOTICE_DIR", ""),
                 os.environ.get("NOTICE_WAIVER_FILE", "")) if value]
    context = review_values.fingerprint([os.environ.get(key, "") for key in
        ("GHOST_HOST", "GHOST_ACCOUNT_NAME", "BD_ACCOUNT_REF", "PAPERLESS_URL")])
    # IBKR v4.3.4 app.py:606-615: incomplete runs cannot certify resolution.
    plan = None if code else action_notifications.plan_action_notification(actions,
        os.environ.get("ACTIVITY_REVIEW_FILE") or None, context, inputs=protected,
        mode="coverage" if os.environ.get("NOTICE_COVERAGE") == "1" else "normal")
    if plan is not None and not plan["due"]:
        report_notification_result("not required")
        return code
    label = "Failure" if code else "Action"
    try:
        settings = config.load_notification_config()
    except Exception:
        log.warning("%s notification could not be sent", label)
        report_notification_result("invalid configuration")
        return code
    try:
        if settings is None:
            report_notification_result("disabled")
            return code
        summary = outcome.notification_summary(errors)
        details = [f"Action required: {reason} count={count}. {outcome.ACTION_INSTRUCTIONS[reason]}"
                   for reason, count in action_notifications.action_groups(actions).items()]
        if plan is not None:
            details.extend(f"Action cleared: {reason} count=0." for reason in plan["cleared"])
        if details:
            summary = "\n".join(([outcome.failure_summary(errors & outcome.FAILURE_CODES)] if code else []) + details)
        # IBKR v4.3.4 app.py:647-650: action-only titles must not claim failure.
        title = notify.NOTIFY_TITLE if code else (
            "ghostfolio-boursedirect-sync: user action resolved"
            if plan is not None and plan["cleared"] and not plan["document"]["groups"]
            else "ghostfolio-boursedirect-sync: user action required")
        status = notify.send_notification(settings, title, summary)
        if status == "sent":
            log.info("%s notification sent", label)
            if plan is not None and (plan["document"]["groups"] or plan["cleared"]):
                action_notifications.confirm_action_notification(plan)
            report_notification_result("sent")
        elif status == "timeout":
            log.warning("%s notification unconfirmed (timeout; not retried)", label)
            report_notification_result("timeout, delivery unconfirmed")
        else:
            log.warning("%s notification not delivered", label)
            report_notification_result("invalid configuration" if status == "invalid_destination" else "failed")
    except Exception:
        log.warning("%s notification could not be sent", label)
        report_notification_result("failed")
    return code


# IBKR v4.3.4 app.py:583-588: delivery diagnostics do not affect financial status.
def report_notification_result(status: str) -> None:
    """Log one fixed transport result with a shared troubleshooting hint."""
    warning = status not in ("sent", "not required")
    log.log(logging.WARNING if warning else logging.INFO, "Notification result: %s%s", status,
            "; inspect APPRISE_URLS/APPRISE_TIMEOUT and the local log" if warning else "")
