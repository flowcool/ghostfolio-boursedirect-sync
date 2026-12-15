## 1. Confirm the Source

- [x] 1.1 Read the original notice through the existing read-only source. Run `pdftotext -layout <private-original.pdf> -`. Confirm the labels, ISIN, dates, quantity, unit price, debit and coupon credit. Keep only the anonymized parser fixture under `tests/fixtures/`. Retain the original in private storage.
- [x] 1.2 Pre-production gate. Confirm the posting date of the debit and of the shares from the broker cash journal or the next monthly statement. If the date is not the coupon date, stop and correct the dating rule in the spec. Do not write in production before this proof. Accepted 2026-12-15 on statement evidence: the statement closed 2026-11-30 has no debit, so posting is after the closing and dating at the payment date counts it once. The exact posting day is not proven; check it on the December statement.

## 2. Import

- [x] 2.1 Update `notices.py`, `models.py` and `sync.py` for the pair. Add tests in `tests/test_notice_stops.py` for: the real anonymized notice (one BUY at the coupon date, one coupon); a debit that differs from quantity times price (`amount_check_failed`); a missing coupon, a missing leg and a second pair (`unknown_operation`); a repeat run with zero creations. Run `python -m pytest tests/test_notice_stops.py -k optional_dividend -q`.
- [x] 2.2 Test the identity of the ETF purchase and of the ordinary coupon. The identities with and without the new rows must be equal. Run `python -m pytest tests/test_notice_stops.py -k optional_dividend -q`.
- [x] 2.3 Verify that the cash balance counts the BUY net cash and the coupon once, with their dates, when the same notice is read twice. Run `python -m pytest tests/test_notice_stops.py -k optional_dividend -q`.
- [x] 2.4 Run `.venv/bin/python -m ruff check ghostfolio_boursedirect_sync` and `.venv/bin/python -m mypy --strict ghostfolio_boursedirect_sync`.

## 3. Qualify the Candidate

- [x] 3.1 Simulate with the native one-shot container and `--rm` in the empty and golden Ghostfolio labs. Use the retained PDF. Confirm the BUY, the coupon and the ETF purchase fields. Done 2026-12-15 (empty and golden labs).
- [x] 3.2 Run the same local candidate with `DRY_RUN=0` and `--rm` inside each reserved lab. In the golden lab, import the ETF purchase and the coupon with the prior connector first. Confirm the exact BUY, one ETF purchase, one coupon, and zero new activities on repeat. Retain the proof for the immutable local image ID. Qualify the exact registry digest before an authorized release and Infra handoff. Done 2026-12-15: golden created=1 after the prior image seeded the ETF purchase and the coupon; repeat created=0.
