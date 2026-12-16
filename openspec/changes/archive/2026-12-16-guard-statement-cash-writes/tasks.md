## 1. Guard cash writes

- [x] 1.1 Test custody fees and stopped operations on both sides of the latest closing. Use retained anonymized notices and a reconciled statement. Run `python -m pytest -q tests/test_cash_balance.py`.
- [x] 1.2 Test the same live and simulation errors with and without an unrelated selected activity. Test that simulation reports an equal account balance as unchanged. Run the same offline test file.
- [x] 1.3 Apply the cash decision in `app.py`. Keep custody dates in `notices.py` and `models.py`. Reuse the cash account comparison in `ghostfolio.py`.
- [x] 1.4 Run Ruff, strict mypy and the full offline suite. Compare cash eligibility against the previous code with the retained fixtures.
