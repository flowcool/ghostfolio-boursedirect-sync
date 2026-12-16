"""Review file behavior; financial examples derive from anonymized PDF fixtures."""

import json
import os
from hashlib import sha256
from types import SimpleNamespace

import pytest

from ghostfolio_boursedirect_sync import review_executor, review_files, review_matching


def test_private_review_roundtrip_detects_concurrent_operator_edit(tmp_path):
    path = tmp_path / "review.yaml"
    state = review_files.open_review(str(path), [])
    try:
        review_files.publish_review(state, {"version": 1, "proposals": {}})
        assert review_files.read_yaml(path.read_bytes())["version"] == 3
        assert path.stat().st_mode & 0o777 == 0o640
        for companion in (".state.yaml", ".journal.yaml", ".lock"):
            companion_path = type(path)(str(path) + companion)
            if companion_path.exists():
                assert companion_path.stat().st_mode & 0o777 == 0o640
        path.write_bytes(path.read_bytes() + b"\n")
        with pytest.raises(RuntimeError):
            review_files.assert_unchanged(state)
    finally:
        review_files.close_review(state)


@pytest.mark.parametrize("kind", ["public-parent", "group-write-parent", "public-file", "group-write-file", "symlink", "missing", "hardlink", "overlap"])
def test_unsafe_review_paths_fail_before_financial_work(tmp_path, kind):
    source = tmp_path / "source.yaml"
    source.write_text("version: 1")
    source.chmod(0o600)
    path = tmp_path / "review.yaml"
    if kind == "public-parent":
        tmp_path.chmod(0o755)
    elif kind == "group-write-parent":
        tmp_path.chmod(0o770)
    elif kind == "group-write-file":
        path.write_text("version: 1")
        path.chmod(0o660)
    elif kind == "public-file":
        path.write_text("version: 1")
        path.chmod(0o644)
    elif kind == "symlink":
        path.symlink_to(source)
    elif kind == "missing":
        path = tmp_path / "missing" / "review.yaml"
    elif kind == "hardlink":
        os.link(source, path)
    elif kind == "overlap":
        path = source
    with pytest.raises(RuntimeError):
        review_files.open_review(str(path), [str(source)])


def test_decision_yes_is_literal_and_duplicate_yaml_keys_are_rejected():
    assert review_files.read_yaml(b"decision: yes")["decision"] == "yes"
    assert review_files.read_yaml(b"decision: true")["decision"] is True
    with pytest.raises(RuntimeError):
        review_files.read_yaml(b"version: 1\nversion: 2\n")



def sample():
    from test_activity_evidence import existing_row, proposed

    row = existing_row(userId="owner", tags=[], fee=2)
    event = proposed()
    events = review_matching.source_events([event], "TESTACCOUNT", {event.comment: [{"sha256": "a" * 64}]})
    return row, event, events


@pytest.mark.parametrize(("version", "original_digest"), [
    (1, "b1f04274bb8778d6e616cb6358f69b61988a8473b777ed82658b9c8a2d1a3a3e"),
    (2, "768c720b4acfb2c14271d4aef92d81b685fb08ec6a811361a55e69bc38d71986"),
    (3, "d38ede9d5807ac40525ce29cfadffcdf2b60b3fbb03016bfe73f928a8492f9ae"),
])
def test_review_bytes_match_before_split(tmp_path, monkeypatch, version, original_digest):
    # The digests come from the pre-split writer with the same anonymized proposal.
    monkeypatch.setattr(review_matching, "uuid4", lambda: SimpleNamespace(hex="1" * 32))
    row, _, events = sample()
    proposals, _ = review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"})
    # Legacy fixtures use explicit values. The YAML loader expands aliases.
    legacy = json.loads(json.dumps(proposals))
    path = tmp_path / "review.yaml"
    if version == 1:
        review_files.atomic_yaml(path, {"version": 1, "proposals": legacy})
    elif version == 2:
        review_files.atomic_yaml(path, {
            "version": 2, "reference_updates": {}, "activity_corrections": legacy,
        })
    else:
        state = review_files.open_review(str(path), [])
        try:
            review_files.publish_review(state, {"version": 1, "proposals": proposals})
        finally:
            review_files.close_review(state)
    original = path.read_bytes()
    assert sha256(original).hexdigest() == original_digest
    review_files.atomic_yaml(path, review_files.read_yaml(original))
    assert path.read_bytes() == original

    state = review_files.open_review(str(path), [])
    try:
        assert state["document"]["proposals"] == proposals
        review_files.publish_review(state, state["document"])
        view = path.read_bytes()
        assert sha256(view).hexdigest() == "d38ede9d5807ac40525ce29cfadffcdf2b60b3fbb03016bfe73f928a8492f9ae"
        private = state["state_path"].read_bytes()
        assert sha256(private).hexdigest() == "be081d881c53cd6448c87ca267b384788628a0356e8230827a0130807a90d11b"
        review_files.publish_review(state, state["document"])
        assert path.read_bytes() == view
        assert state["state_path"].read_bytes() == private
    finally:
        review_files.close_review(state)


def test_proposal_keeps_notes_and_consent_only_for_unchanged_evidence():
    row, event, events = sample()
    row["comment"] += "\n\nPrivate note"
    first, held = review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"})
    item = next(iter(first.values()))
    assert held == {event.comment}
    assert item["changed fields"] == ["fee"]
    assert item["proposed values"]["comment"].endswith("Private note")
    item["approve"] = "yes"
    same, _ = review_matching.refresh_proposals(first, events, [row], {"TESTACCOUNT": "target"})
    assert next(iter(same.values()))["approve"] == "yes"
    changed, _ = review_matching.refresh_proposals(same, events, [{**row, "fee": 3}], {"TESTACCOUNT": "target"})
    assert next(iter(changed.values()))["approve"] is None


@pytest.mark.parametrize("change", [{"quantity": 5}, {"type": "SELL"}, {"accountId": "other"},
    {"currency": "USD"}, {"assetProfile": {"symbol": "OTHER", "dataSource": "YAHOO"}},
    {"assetProfile": {"symbol": "EXAMPLE.PA", "dataSource": "YAHOO", "isin": "FR0000000002"}}])
def test_manual_yes_cannot_approve_immutable_or_conflicting_fields(change):
    row, event, events = sample()
    row.update(change)
    if change.get("type") == "SELL":
        with pytest.raises(RuntimeError, match="invalid_identity"):
            review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"})
        return
    with pytest.raises(RuntimeError, match="owned_activity_conflict"):
        review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"})
    # A nearby unowned row stays a blocked review proposal, never executable.
    row["comment"] = "Manual note"
    proposals, held = review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"})
    if proposals:
        assert not next(iter(proposals.values()))["actionable"]
        assert event.comment in held


@pytest.mark.parametrize("comment", [
    "Manual note",
    "BD#v1#unknown-import#" + "a" * 64 + "\n\nKeep historical notes",
    "BD#v2#" + "a" * 64 + "#" + "b" * 64,
])
def test_unchanged_unowned_duplicate_does_not_require_migration(comment):
    row, event, events = sample()
    row.update(comment=comment, fee=1)
    proposals, held = review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"})
    assert proposals == {}
    assert held == set()


def test_changed_yes_cannot_be_replaced_by_immediate_profile_authority():
    row, event, events = sample()
    first, _ = review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"}, reconciliation="conservative")
    next(iter(first.values()))["approve"] = "yes"
    changed, _ = review_matching.refresh_proposals(first, events, [{**row, "fee": 3}],
                                        {"TESTACCOUNT": "target"}, reconciliation="conservative")
    item = next(iter(changed.values()))
    assert item["approve"] is None
    assert not item["automatic eligible"]


def test_competing_candidates_hold_only_related_events_even_with_one_yes():
    row, event, events = sample()
    row["comment"] = "Manual note"
    alternative = {**row, "id": "alternative"}
    proposals, held = review_matching.refresh_proposals({}, events, [row, alternative], {"TESTACCOUNT": "target"})
    next(iter(proposals.values()))["approve"] = "yes"
    selected = review_executor.selected_proposals(proposals)
    assert held == {event.comment}
    assert selected == []


def test_missing_source_clears_authority_and_keeps_hold():
    row, event, events = sample()
    first, _ = review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"})
    next(iter(first.values()))["approve"] = "yes"
    missing, held = review_matching.refresh_proposals(first, {}, [row], {"TESTACCOUNT": "target"})
    item = next(iter(missing.values()))
    assert held == {event.comment}
    assert not item["actionable"]
    assert item["approve"] is None


def test_legacy_migration_requires_reproducible_pdf_hash_inputs():
    import hashlib
    import json
    from decimal import Decimal
    from pathlib import Path

    from ghostfolio_boursedirect_sync import notices, sync

    text = (Path(__file__).parent / "fixtures" / "pdf_buy.txt").read_text().replace("TEST ACCOUNT", "TESTACCOUNT")
    notice = notices.parse_text(text)
    event = sync.activity(notice.trades[0], {notice.trades[0].isin: "EXAMPLE.PA"}, "target",
                          notice.account_ref, sync.notice_namespace(notice), 0)
    events = review_matching.source_events([event], notice.account_ref, {event.comment: [{"sha256": "a" * 64}]})
    # Independent reproduction of legacy-wip notice_identity; no edited review input.
    namespace = hashlib.sha256(b'["TESTACCOUNT PEA","target"]').hexdigest()
    body = {"kind": "BUY", "date": "2025-02-03", "isin": "FR0000120271",
            "execution_time": "12:00:00", "quantity": "4", "unit_price": "25.5",
            "brokerage": "1", "vat": "0", "debit": "103", "credit": "0"}
    digest = hashlib.sha256((json.dumps(body, sort_keys=True, separators=(",", ":")) + ":1").encode()).hexdigest()
    reference = f"BD#v2#{namespace}#{digest}"
    assert events[event.comment]["legacy"] == [reference]
    row, _, _ = sample()
    row.update(date=event.date, quantity=event.quantity, unitPrice=event.unit_price,
               fee=3, comment=reference + "\n\nKeep notes")
    row["assetProfile"]["isin"] = event.isin
    proposals, _ = review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"})
    proposal = next(iter(proposals.values()))
    assert proposal["actionable"]
    assert proposal["changed fields"] == ["comment"]
    assert proposal["proposed values"]["fee"] == "3"
    assert proposal["proposed values"]["comment"] == event.comment + "\n\nKeep notes"
    # Migration must precede the separately authorized TTF fee correction.
    row["fee"] = 1
    events[event.comment]["brokerage"] = "1"
    events[event.comment]["values"]["fee"] = "1.30"
    events[event.comment]["payload"]["fee"] = Decimal("1.30")
    ttf_migration, _ = review_matching.refresh_proposals({}, events, [row], {"TESTACCOUNT": "target"})
    migrating = next(iter(ttf_migration.values()))
    assert migrating["changed fields"] == ["comment"]
    assert not migrating["ttf eligible"]

    # Missing execution-time evidence must not invent an old identity.
    missing = notices.parse_text(text.replace("Heure Execution: 12:00:00         Lieu: DEUTSCHER KASSENVEREIN GRUPPE DEUTSC", ""))
    missing_event = sync.activity(missing.trades[0], {missing.trades[0].isin: "EXAMPLE.PA"}, "target",
                                  missing.account_ref, sync.notice_namespace(missing), 0)
    missing_events = review_matching.source_events([missing_event], missing.account_ref, {})
    assert missing_events[missing_event.comment]["legacy"] == []
    unchanged, held = review_matching.refresh_proposals({}, missing_events, [row], {"TESTACCOUNT": "target"})
    assert unchanged == {} and held == set()
    # Different financial values still require reproducible correction evidence.
    row["fee"] = 3
    blocked, _ = review_matching.refresh_proposals({}, missing_events, [row], {"TESTACCOUNT": "target"})
    assert not next(iter(blocked.values()))["actionable"]


def test_group_readable_parent_is_accepted_and_files_are_0640_under_any_umask(tmp_path):
    tmp_path.chmod(0o750)
    old = os.umask(0o077)
    try:
        state = review_files.open_review(str(tmp_path / "review.yaml"), [])
        try:
            review_files.publish_review(state, {"version": 1, "proposals": {}})
        finally:
            review_files.close_review(state)
    finally:
        os.umask(old)
    for name in ("review.yaml", "review.yaml.lock", "review.yaml.state.yaml"):
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o640
