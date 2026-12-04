## 1. Confirm the Source

- [ ] 1.1 Read the original operation notice through the existing read-only source. Run `pdftotext -layout <private-original.pdf> -`. Confirm the label, ISIN, date, credit column, quantity, unit price, gross, commission, and printed tax fields. Keep only the anonymized parser fixture under `tests/fixtures/`. Retain the original in private storage.

## 2. Import and Alert

- [ ] 2.1 Update `notices.py`, `models.py`, `sync.py`, and the Ghostfolio readback path for the confirmed payment. Check that the added comment works with the existing first-line identity. Add tests in `tests/test_notice_stops.py` for the real notice, invalid amounts, unsupported variants, repeat import, and a coupon with its identity from the prior connector. Run `python -m pytest tests/test_notice_stops.py -k capital_repayment -q`.
- [ ] 2.2 Use the existing action reporting in `app.py` and `action_notifications.py`. Test the threshold at EUR 10.00 and EUR 10.01, the redacted alert, and exit 0. Use derived data for the threshold boundaries. Run `python -m pytest tests/test_notice_stops.py -k capital_repayment -q`.
- [ ] 2.3 Verify that the existing cash-balance path adds the later credit once when the same notice is read twice. Run `python -m pytest tests/test_notice_stops.py -k capital_repayment -q`.

## 3. Qualify the Candidate

- [ ] 3.1 Simulate with `docker compose run --rm importer` in the empty and golden Ghostfolio labs. Use the retained PDF. Confirm the existing BUY scenario and the Prosus dividend fields.
- [ ] 3.2 Use `docker compose run --rm -e DRY_RUN=0 importer` inside each reserved lab. Exercise the mix of new and already imported activities. In the golden lab, import the coupon with the prior connector on the same notice or restore its proved activity. Confirm the exact Prosus activity, one ordinary coupon, and zero new activities on repeat. Retain the proof for the candidate image digest. Use that digest for authorized release and Infra handoff.
