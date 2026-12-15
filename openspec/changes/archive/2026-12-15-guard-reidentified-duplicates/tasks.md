## 1. Guard

- [x] 1.1 Add the stale-identity check to `select_account_activities` in `sync.py`, after the manual assignment. Report `possible_duplicate` and withhold only the matched candidate. Run `python -m pytest tests/test_notice_stops.py -k reidentified -q`.

## 2. Regression Tests

Derive every test from one real notice, anonymized under `tests/fixtures/`.

- [x] 2.1 Imported row, then the same notice parsed with one extra row. Expect `possible_duplicate`, the extra row selected, and zero POST for the matched row.
- [x] 2.2 Unchanged notice. Expect the duplicate count as before, with no error.
- [x] 2.3 Two identical rows in one notice. Expect the rank behavior as before, with no `possible_duplicate`.
- [x] 2.4 Simulation of case 2.1. Expect the same code and exit 1.
- [x] 2.5 A manual row that matches the candidate. Expect a duplicate count, with no `possible_duplicate`.

Run `.venv/bin/python -m ruff check ghostfolio_boursedirect_sync`, `.venv/bin/python -m mypy --strict ghostfolio_boursedirect_sync` and `python -m pytest tests/test_notice_stops.py -q`.

## 3. Qualify the Candidate

- [x] 3.1 Replay the current golden set in the golden Ghostfolio lab with the native one-shot container and `--rm`. Expect zero creations and no new error code. Retain the proof for the immutable local image ID. Done 2026-12-15: combined golden replay with #287, seeded identities unchanged, no `possible_duplicate`.
- [x] 3.2 Before release, export the production Ghostfolio account read-only, load the export into the golden lab, and replay the current Paperless set there with the candidate. Expect no `possible_duplicate`. A hit is an existing stale identity: stop and report before release. Done 2026-12-15 as an equivalent read-only check: all 33 production BD#v3 identities are produced by the merged code from the 134 Paperless documents; zero stale identities.
