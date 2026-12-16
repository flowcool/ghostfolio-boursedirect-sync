"""Pure mapping and trade conversion; pinned ibkr sync.py:58 and ghostfolio.py:64."""

import hashlib
import json
from collections import Counter
from collections.abc import Iterator, Set
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from heapq import heappop, heappush
from pathlib import Path

import yaml

from ghostfolio_boursedirect_sync.ghostfolio import (
    activity_instant,
    identity_marker,
    parse_identity,
)
from ghostfolio_boursedirect_sync.models import (
    Activity,
    ActivityIndex,
    ExistingActivity,
    Notice,
    Selection,
    Trade,
)


def canonical_decimal(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def trade_content(trade: Trade) -> str:
    values = [trade.type, trade.date.isoformat(), trade.isin,
              *(canonical_decimal(v) for v in (trade.quantity, trade.unit_price, trade.fee)), "EUR"]
    if trade.operation_label:
        values.append(trade.operation_label)
    return json.dumps(values, separators=(",", ":"))


def notice_namespace(notice: Notice, *, labels: set[str] | None = None) -> str:
    """BD adapter of source identity: rows, not regenerated PDF bytes.

    Legacy notice_identity uses normalized source fields (legacy-wip:4256).
    Sorting preserves duplicate multiplicity and removes page/row-order effects.
    """
    trades = (trade_content(trade) for trade in notice.trades
              if labels is None or trade.operation_label is None or trade.operation_label in labels)
    basis = json.dumps([notice.account_ref, sorted(trades)], separators=(",", ":"))
    return hashlib.sha256(basis.encode()).hexdigest()[:16]


def ranked_trades(notice: Notice) -> Iterator[tuple[Trade, str, int]]:
    # Each labelled operation keeps the ordinary rows and its own label in its namespace.
    namespaces = {label: notice_namespace(notice, labels={label} if label else set())
                  for label in {trade.operation_label for trade in notice.trades}}
    ranks: Counter[Trade] = Counter()
    for trade in notice.trades:
        yield trade, namespaces[trade.operation_label], ranks[trade]
        ranks[trade] += 1


def load_mapping(path: str) -> dict[str, str]:
    if not path:
        return {}
    try:
        data: object = yaml.safe_load(Path(path).read_text())
    except (OSError, ValueError, yaml.YAMLError):
        raise RuntimeError("invalid_mapping") from None
    if not isinstance(data, dict) or not isinstance(data.get("symbol_mapping"), dict):
        raise RuntimeError("invalid_mapping")
    raw = data["symbol_mapping"]
    if any(not isinstance(k, str) or not isinstance(v, str) or not v.strip() for k, v in raw.items()):
        raise RuntimeError("invalid_mapping")
    return dict(raw)


def activity(trade: Trade, mapping: dict[str, str], account_id: str, source_account: str,
             namespace: str, rank: int) -> Activity:
    symbol = mapping.get(trade.isin)
    if not symbol:
        raise RuntimeError("unresolved_security")
    content = f"{trade_content(trade)}|{rank}"
    key = hashlib.sha256(content.encode()).hexdigest()[:16]
    comment = f"BD#v3#{source_account}:{trade.type}:{namespace}.{key}"
    if trade.operation_label:
        comment += f"\n\n{trade.operation_label}"
    return Activity(
        account_id=account_id, symbol=symbol, date=f"{trade.date}T00:00:00+00:00",
        quantity=trade.quantity, unit_price=trade.unit_price, fee=trade.fee,
        comment=comment,
        isin=trade.isin, type=trade.type,
        brokerage=trade.brokerage, legacy=trade.legacy,
    )


def legacy_notice_identity(activity: Activity) -> str | None:
    """Exact legacy-wip:4243 notice_identity; never infer a historical v1 hash."""
    evidence = activity.legacy
    if evidence is None:
        return None
    namespace = hashlib.sha256(json.dumps([evidence.account_ref, activity.account_id],
                                         separators=(",", ":")).encode()).hexdigest()
    basis = json.dumps(dict(evidence.fields), sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256((basis + ":" + str(evidence.occurrence)).encode()).hexdigest()
    return f"BD#v2#{namespace}#{digest}"


def attribute_ttf_rows(notice: Notice) -> tuple[Notice, tuple[str, ...]]:
    """Return independently usable trades and ISINs with ambiguous TTF."""
    if not notice.ttf_rows:
        return notice, ()
    additions: dict[tuple[date, str], Decimal] = {}
    failed: set[str] = set()
    failed_keys: set[tuple[date, str]] = set()
    for tax in notice.ttf_rows:
        matches = [trade for trade in notice.trades
                   if trade.type == "BUY" and trade.date == tax.date and trade.isin == tax.isin]
        if len(matches) != 1:
            failed.add(tax.isin)
            failed_keys.add((tax.date, tax.isin))
        else:
            key = (tax.date, tax.isin)
            additions[key] = additions.get(key, Decimal(0)) + tax.amount
    trades = tuple(
        replace(trade, fee=trade.fee + (additions.get((trade.date, trade.isin), Decimal(0))
                                      if trade.type == "BUY" else Decimal(0)))
        for trade in notice.trades
        if not (trade.type == "BUY" and
                ((trade.date, trade.isin) in failed_keys
                 or any(day == trade.date and not isin for day, isin in failed_keys)))
    )
    return replace(notice, trades=trades, ttf_rows=()), tuple(sorted(failed))


def _same_activity(candidate: Activity, existing: ExistingActivity) -> bool:
    """Compare all Ghostfolio fields that define an owned activity."""
    return (
        existing.account_id == candidate.account_id
        and existing.date == activity_instant(candidate.date)
        and existing.type == candidate.type
        and existing.symbol == candidate.symbol
        and existing.data_source == candidate.data_source
        and existing.currency == candidate.currency
        and existing.quantity == candidate.quantity
        and existing.unit_price == candidate.unit_price
        and existing.fee == candidate.fee
    )


def _same_security(candidate: Activity, existing: ExistingActivity) -> bool:
    return existing.symbol == candidate.symbol or (
        candidate.isin is not None and existing.isin is not None and existing.isin == candidate.isin
    )


def _same_guard_shape(candidate: Activity, row: ExistingActivity, instant: datetime) -> bool:
    return (row.account_id == candidate.account_id and row.type == candidate.type
            and _same_security(candidate, row) and row.date == instant
            and row.quantity == candidate.quantity and row.unit_price == candidate.unit_price
            and row.fee == candidate.fee)


def _manual_rows(
    candidate: Activity, existing: ActivityIndex, consumed: set[str],
) -> list[tuple[int, ExistingActivity]]:
    candidate_day = activity_instant(candidate.date)
    matches: list[tuple[int, ExistingActivity]] = []
    for row in existing.rows:
        if row.id in consumed or row.account_id != candidate.account_id or not row.active:
            continue
        if row.comment.startswith("BD#v3#"):
            continue
        if row.type != candidate.type or row.data_source != candidate.data_source:
            continue
        if not _same_security(candidate, row):
            continue
        distance = abs((row.date.date() - candidate_day.date()).days)
        if distance > (3 if candidate.type == "DIVIDEND" else 2):
            continue
        matches.append((distance, row))
    return matches


def _manual_exact(candidate: Activity, row: ExistingActivity) -> bool:
    """BD net-cash adaptation of pinned IBKR sync.py:718; no float tolerance."""
    if row.currency != candidate.currency:
        return False
    if candidate.type != "DIVIDEND":
        return row.quantity == candidate.quantity and row.unit_price == candidate.unit_price
    with localcontext() as context:
        context.prec = max(28, sum(len(format(v, "f")) for v in (
            row.quantity, row.unit_price, row.fee, candidate.quantity, candidate.unit_price)) + 2)
        return row.quantity * row.unit_price - row.fee == candidate.quantity * candidate.unit_price


def unresolved_alias_rows(candidate: Activity, existing: ActivityIndex) -> list[ExistingActivity]:
    """Cash/date agreement under an unverified symbol is uncertainty, never identity.

    Approved available-notice adaptation; this cannot authorize a correction.
    """
    # An ISIN-shaped Yahoo fallback needs mapping verification. Equal cash
    # under unrelated ordinary symbols must not hide an otherwise absent row.
    if (candidate.type != "DIVIDEND" or not candidate.isin
            or candidate.symbol.split(".", 1)[0] != candidate.isin):
        return []
    return [row for row in existing.rows if row.account_id == candidate.account_id
            and row.active and row.type == "DIVIDEND" and row.data_source == "YAHOO"
            and not row.comment.startswith("BD#v3#") and not _same_security(candidate, row)
            and not (candidate.isin and row.isin and candidate.isin != row.isin)
            and abs((row.date.date() - activity_instant(candidate.date).date()).days) <= 31
            and _manual_exact(candidate, row)]


def _manual_assignment(
    matches: list[list[tuple[int, ExistingActivity]]], candidates: list[Activity],
) -> dict[int, str]:
    """Solve independent groups separately; only exact shared rows connect them."""
    exact = [[(distance, row) for distance, row in group
              if _manual_exact(candidate, row)]
             for candidate, group in zip(candidates, matches, strict=True)]
    by_row: dict[str, list[int]] = {}
    for i, group in enumerate(exact):
        for _, row in group:
            by_row.setdefault(row.id, []).append(i)
    pending = {i for i, group in enumerate(exact) if group}
    seen_rows: set[str] = set()
    assigned: dict[int, str] = {}
    for seed in range(len(candidates)):
        if seed not in pending:
            continue
        stack = [seed]
        members = []
        while stack:
            i = stack.pop()
            if i not in pending:
                continue
            pending.remove(i)
            members.append(i)
            for _, row in exact[i]:
                if row.id not in seen_rows:
                    seen_rows.add(row.id)
                    stack.extend(by_row[row.id])
        members.sort()
        if len(members) == 1:
            i = members[0]
            _, row = min(exact[i], key=lambda item: (item[0], item[1].date, item[1].id))
            assigned[i] = row.id
        else:
            local = _assign_manual_component([exact[i] for i in members],
                                             [candidates[i] for i in members])
            assigned.update((members[i], row_id) for i, row_id in local.items())
    return assigned


def _assign_manual_component(
    matches: list[list[tuple[int, ExistingActivity]]], candidates: list[Activity],
) -> dict[int, str]:
    """BD adaptation of IBKR sync.py:546,623; approved maximum/minimum-distance rule.

    Unit-capacity residual paths maximize one-to-one matches. Shortest paths
    minimize total calendar-day distance. Potentials keep reverse costs usable
    with Dijkstra; stable node order resolves equal-cost assignments.
    """
    rows = sorted({row.id: row for group in matches for _, row in group}.values(),
                  key=lambda row: (row.date, row.id))
    offset = len(candidates) + 1
    row_nodes = {row.id: offset + i for i, row in enumerate(rows)}
    sink = offset + len(rows)
    graph: list[list[tuple[int, int]]] = [[] for _ in range(sink + 1)]
    residual: set[tuple[int, int]] = set()
    for i, group in enumerate(matches, 1):
        graph[0].append((i, 0))
        graph[i].append((0, 0))
        residual.add((0, i))
        for distance, row in sorted(group, key=lambda item: (item[0], item[1].date, item[1].id)):
            if not _manual_exact(candidates[i - 1], row):
                continue
            target = row_nodes[row.id]
            graph[i].append((target, distance))
            graph[target].append((i, -distance))
            residual.add((i, target))
    for target in row_nodes.values():
        graph[target].append((sink, 0))
        graph[sink].append((target, 0))
        residual.add((target, sink))
    potentials = [0] * len(graph)
    while True:
        distances = {0: 0}
        previous: dict[int, int] = {}
        queue = [(0, 0)]
        while queue:
            cost, node = heappop(queue)
            if cost != distances[node]:
                continue
            for target, weight in graph[node]:
                if (node, target) not in residual:
                    continue
                distance = cost + weight + potentials[node] - potentials[target]
                if target not in distances or distance < distances[target]:
                    distances[target] = distance
                    previous[target] = node
                    heappush(queue, (distance, target))
        if sink not in distances:
            break
        for node, distance in distances.items():
            potentials[node] += distance
        node = sink
        while node:
            parent = previous[node]
            residual.remove((parent, node))
            residual.add((node, parent))
            node = parent
    ids = {node: row_id for row_id, node in row_nodes.items()}
    return {i - 1: ids[target] for i in range(1, offset)
            for target, _ in graph[i] if target in ids and (target, i) in residual}


def select_account_activities(
    candidates: list[Activity], existing: ActivityIndex, *, now: datetime | None = None,
    reserved_existing_ids: set[str] | None = None,
    current_markers: Set[str] | None = None,
) -> Selection:
    """IBKR app.py:234: isolated selection with BD exact manual assignment."""
    instant = now or datetime.now(UTC)
    unique: dict[str, Activity] = {}
    conflicts: set[str] = set()
    errors: list[str] = []
    duplicates = 0
    for candidate in sorted(candidates, key=lambda item: (item.date, item.comment)):
        if not parse_identity(candidate.comment, candidate.type):
            raise RuntimeError("invalid_identity")
        if activity_instant(candidate.date) > instant:
            errors.append("future_activity")
            continue
        marker = identity_marker(candidate.comment)
        previous = unique.get(marker)
        if previous is not None:
            if previous == candidate:
                duplicates += 1
            else:
                conflicts.add(marker)
                errors.append("owned_activity_conflict")
            continue
        occupied = existing.identities.get(marker, ())
        if occupied:
            if len(occupied) == 1 and _same_activity(candidate, occupied[0]):
                duplicates += 1
            else:
                errors.append("owned_activity_conflict")
            continue
        unique[marker] = candidate
    pending = [item for key, item in unique.items() if key not in conflicts]
    # One ledger scan per unique eligible source, including non-exact nearby rows.
    matches = [_manual_rows(candidate, existing, reserved_existing_ids or set()) for candidate in pending]
    assigned = _manual_assignment(matches, pending)
    duplicates += len(assigned)
    if current_markers is None:
        current_markers = {identity_marker(candidate.comment) for candidate in candidates}
    # The identity index contains only connector-owned v3 rows.
    stale_rows = [row for marker, rows in existing.identities.items() if marker not in current_markers
                  for row in rows if row.active]
    shapes = [replace(candidate, comment="", brokerage=None) for candidate in pending]
    dates = {shape: activity_instant(shape.date) for shape in dict.fromkeys(shapes)}
    stale_matches = {shape: [row for row in stale_rows if _same_guard_shape(shape, row, instant)]
                     for shape, instant in dates.items()}
    stale_claims = Counter(row.id for rows in stale_matches.values() for row in rows)
    unmatched = Counter(shape for i, shape in enumerate(shapes) if i not in assigned)
    manual_shapes = {shapes[i] for i, row_id in assigned.items()
                     if any(row.id == row_id and _same_guard_shape(shapes[i], row, dates[shapes[i]])
                            for _, row in matches[i])}
    # A manual record resolves a repeated execution only when distinct ledger rows cover the group.
    reconciled = {shape for shape in manual_shapes
                  if stale_matches[shape] and len(stale_matches[shape]) == unmatched[shape]
                  and all(stale_claims[row.id] == 1 and row.currency == shape.currency
                          for row in stale_matches[shape])}
    selected = []
    consumed = set(assigned.values())
    for i, candidate in enumerate(pending):
        if i in assigned:
            continue
        shape = shapes[i]
        if (any(row.id not in consumed for _, row in matches[i])
                or (stale_matches[shape] and shape not in reconciled)):
            errors.append("possible_duplicate")
        elif shape in reconciled:
            duplicates += 1
        else:
            selected.append(candidate)
    # IBKR sync.py:580,960 checks net holdings after duplicates are removed.
    # BD uses exact chronological running quantities, SELL first on equal dates.
    positions = dict(existing.positions)
    guarded = []
    for candidate in sorted(selected, key=lambda a: (a.date, a.type != "SELL", a.comment)):
        if candidate.type in ("BUY", "SELL"):
            key = (candidate.account_id, candidate.symbol)
            current = positions.get(key, Decimal(0))
            with localcontext() as context:
                context.prec = max(28, len(format(current, "f")) + len(format(candidate.quantity, "f")) + 2)
                remaining = (current - candidate.quantity if candidate.type == "SELL"
                             else current + candidate.quantity)
            if candidate.type == "SELL" and remaining < 0:
                errors.append("sell_exceeds_holding")
                continue
            positions[key] = remaining
        guarded.append(candidate)
    return Selection(tuple(guarded), duplicates, tuple(errors))


def ttf_correction_matches(candidate: Activity, existing: ActivityIndex) -> bool:
    """The approved exact TTF predicate, without a separate correction executor."""
    if (candidate.type != "BUY" or candidate.brokerage is None or candidate.fee <= candidate.brokerage
            or activity_instant(candidate.date) > datetime.now(UTC)):
        return False
    occupied = existing.identities.get(candidate.comment, ())
    matches = [row for row in existing.rows if row.active and row.account_id == candidate.account_id
        and row.type == "BUY" and row.date == activity_instant(candidate.date)
        and row.symbol == candidate.symbol and row.data_source == "YAHOO" and row.currency == "EUR"
        and row.quantity == candidate.quantity and row.unit_price == candidate.unit_price
        and row.fee == candidate.brokerage
        and (candidate.isin is None or row.isin is None or row.isin == candidate.isin)
        and (row.id == occupied[0].id if len(occupied) == 1 else not row.comment.startswith("BD#v3#"))]
    return len(matches) == 1
