"""Stops use text extracted from the retained July 9 notice PDF.

Account, ISINs and security names are anonymized. The real coupon and division
have different ISINs. Same-ISIN and unknown-label cases are explicit alterations.
No test claims real Paperless/Ghostfolio acceptance.
"""

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from ghostfolio_boursedirect_sync import notices

FIXTURES = Path(__file__).parent / "fixtures"


def corporate_text():
    return (FIXTURES / "pdf_division_coupon.txt").read_text()


def capital_repayment_text():
    return (FIXTURES / "pdf_capital_repayment.txt").read_text()


OPTIONAL_DIVIDEND_SYMBOLS = {"FR0004040608": "ABCA.PA", "FR0014010HV4": "ETF.PA"}
# Captured with the connector before it recognized the two reinvestment rows.
OPTIONAL_DIVIDEND_COUPON = "BD#v3#TESTACCOUNT:DIVIDEND:c2ccd56ec3e07f13.38de1e35c56f151f"
OPTIONAL_DIVIDEND_ETF = "BD#v3#TESTACCOUNT:BUY:c2ccd56ec3e07f13.21ec3da2c7821ae2"


def optional_dividend_text():
    return (FIXTURES / "pdf_optional_dividend.txt").read_text()


def test_optional_dividend_import_preserves_markers_and_repeats_safely(monkeypatch):
    ledger = []
    code, _, written = run_notices(monkeypatch, {1: optional_dividend_text()}, dry_run=False,
                                   ledger=ledger, symbols=OPTIONAL_DIVIDEND_SYMBOLS)
    assert code == 0 and len(written) == 3
    by_kind = {(row["symbol"], row["type"]): row for row in written}
    buy = by_kind["ABCA.PA", "BUY"]
    assert (buy["date"], buy["quantity"], buy["unitPrice"], buy["fee"], buy["currency"]) == (
        "2026-12-11T00:00:00+00:00", 12, Decimal("4.54"), 0, "EUR")
    marker, separator, label = buy["comment"].partition("\n\n")
    assert marker.startswith("BD#v3#TESTACCOUNT:BUY:") and separator and label == "DIVIDENDE OPTIONNEL"
    coupon = by_kind["ABCA.PA", "DIVIDEND"]
    assert (coupon["quantity"], coupon["unitPrice"], coupon["comment"]) == (1, 50, OPTIONAL_DIVIDEND_COUPON)
    assert by_kind["ETF.PA", "BUY"]["comment"] == OPTIONAL_DIVIDEND_ETF

    code, _, written = run_notices(monkeypatch, {1: optional_dividend_text()}, dry_run=False,
                                   ledger=ledger, symbols=OPTIONAL_DIVIDEND_SYMBOLS)
    assert code == 0 and written == [] and len(ledger) == 3


def test_optional_dividend_creates_only_the_buy_with_prior_activities(monkeypatch):
    head, coupon, etf, _, _ = re.split(r"(?m)(?=^   \d{2}/\d{2}/\d{4})", optional_dividend_text())
    ledger = []
    code, _, prior = run_notices(monkeypatch, {1: head + coupon + etf}, dry_run=False,
                                 ledger=ledger, symbols=OPTIONAL_DIVIDEND_SYMBOLS)
    assert code == 0
    assert {row["comment"] for row in prior} == {OPTIONAL_DIVIDEND_COUPON, OPTIONAL_DIVIDEND_ETF}

    code, _, written = run_notices(monkeypatch, {1: optional_dividend_text()}, dry_run=False,
                                   ledger=ledger, symbols=OPTIONAL_DIVIDEND_SYMBOLS)
    assert code == 0 and len(written) == 1 and len(ledger) == 3
    assert (written[0]["symbol"], written[0]["type"]) == ("ABCA.PA", "BUY")


def test_optional_dividend_preserves_an_existing_capital_repayment_marker(monkeypatch):
    _, repayment = capital_repayment_text().split("AMORTISSEMENT PARTIEL", 1)
    derived = optional_dividend_text() + "   03/12/2026           AMORTISSEMENT PARTIEL" + repayment
    symbols = {**OPTIONAL_DIVIDEND_SYMBOLS, "NL0013654783": "PRX.AS"}

    code, _, written = run_notices(monkeypatch, {1: derived}, dry_run=False, symbols=symbols)
    assert code == 0
    payment, = (row for row in written if row.symbol == "PRX.AS")
    assert payment.comment.partition("\n")[0] == "BD#v3#TESTACCOUNT:DIVIDEND:9488ba8771fadbca.490892302994e3f3"


@pytest.mark.parametrize(("removed", "duplicated", "error"), [
    ("coupon", None, "unknown_operation"),
    ("delivery", None, "unknown_operation"),
    ("debit", None, "unknown_operation"),
    (None, "coupon", "unknown_operation"),
    (None, "pair", "unknown_operation"),
    (None, None, "amount_check_failed"),
])
def test_optional_dividend_stops_only_the_affected_security(removed, duplicated, error, monkeypatch, caplog):
    head, coupon, etf, delivery, debit = re.split(r"(?m)(?=^   \d{2}/\d{2}/\d{4})", optional_dividend_text())
    rows = {"coupon": coupon, "etf": etf, "delivery": delivery, "debit": debit}
    if removed:
        rows.pop(removed)
    if duplicated:
        rows["copy"] = coupon if duplicated == "coupon" else delivery + debit
    if error == "amount_check_failed":
        rows["debit"] = debit.replace("54,48", "54,481")
    derived = head + "".join(rows.values())
    # A done tag can waive an unsupported operation, but cannot clear an amount error.
    done = (1,) if error == "amount_check_failed" else ()
    code, resolved, written = run_notices(monkeypatch, {1: derived}, done, dry_run=False,
                                          symbols=OPTIONAL_DIVIDEND_SYMBOLS)
    assert code == 1 and error in caplog.text
    assert resolved == ["FR0014010HV4"]
    assert [row.symbol for row in written] == ["ETF.PA"]
    if error == "amount_check_failed":
        assert written[0].comment == OPTIONAL_DIVIDEND_ETF


@pytest.mark.parametrize("field", ["COURS : +4,540000000", "54,48"])
def test_optional_dividend_missing_required_field_is_unreadable(field, monkeypatch, caplog):
    derived = optional_dividend_text().replace(field, "")
    code, _, written = run_notices(monkeypatch, {1: derived}, dry_run=False, symbols=OPTIONAL_DIVIDEND_SYMBOLS)
    assert code == 1 and written == [] and "notice_unreadable" in caplog.text


def test_optional_dividend_cash_counts_both_movements_once():
    from ghostfolio_boursedirect_sync import cash
    from ghostfolio_boursedirect_sync.models import Statement

    notice = notices.parse_text(optional_dividend_text())
    statement = Statement("TESTACCOUNT", date(2026, 11, 1), Decimal("1000.00"),
                          date(2026, 11, 30), Decimal("1000.00"), ())

    result = cash.calculate([statement], [notice, notice], "TESTACCOUNT")
    assert result.amount == Decimal("35.02") and result.notices == 1


def test_capital_repayment_preserves_exact_source_cash_and_share_count():
    from datetime import date

    notice = notices.parse_text(capital_repayment_text())

    coupon, payment = notice.trades
    assert notice.stops == ()
    assert coupon.type == "DIVIDEND" and coupon.unit_price == Decimal("33.00")
    assert (payment.type, payment.isin, payment.date) == ("DIVIDEND", "NL0013654783", date(2026, 12, 3))
    assert (payment.quantity, payment.unit_price, payment.fee) == (Decimal(1), Decimal("3.08"), Decimal(0))
    assert payment.net_cash == Decimal("3.08")


def prior_coupon_ledger():
    # Identity produced by the previous connector on this anonymized notice.
    coupon_id = "BD#v3#TESTACCOUNT:DIVIDEND:8886b861c43ee216.914dc7e1203ebc2f"
    return [{"id": "prior-coupon", "accountId": "target", "date": "2026-12-03T00:00:00+00:00",
             "type": "DIVIDEND", "quantity": 1, "unitPrice": 33, "fee": 0, "currency": "EUR",
             "comment": coupon_id, "assetProfile": {
                 "symbol": "EXAMPLE.PA", "dataSource": "YAHOO", "isin": "FR0000000001"}}]


def test_capital_repayment_import_preserves_prior_coupon_and_repeats_safely(monkeypatch, caplog):
    import logging

    ledger = prior_coupon_ledger()
    with caplog.at_level(logging.INFO):
        code, _, written = run_notices(monkeypatch, {1: capital_repayment_text()}, dry_run=False, ledger=ledger)
    assert code == 0 and len(written) == 1
    payment = written[0]
    assert payment["symbol"] == "PRX.AS"
    assert payment["unitPrice"] == Decimal("3.08")
    assert payment["comment"].endswith("\n\nAMORTISSEMENT PARTIEL")
    assert [row["id"] for row in ledger].count("prior-coupon") == 1
    assert "Cycle result: success" in caplog.text

    code, _, written = run_notices(monkeypatch, {1: capital_repayment_text()}, dry_run=False, ledger=ledger)
    assert code == 0 and written == [] and len(ledger) == 2


def test_capital_repayment_readback_rejects_missing_payment_comment(monkeypatch, caplog):
    code, _, written = run_notices(monkeypatch, {1: capital_repayment_text()}, dry_run=False,
                                   ledger=prior_coupon_ledger(), drop_readback_notes=True)
    assert code == 1 and len(written) == 1
    assert "import_unconfirmed" in caplog.text


@pytest.mark.parametrize(("old", "new", "error"), [
    ("3,08\n", "-3,08\n", "amount_check_failed"),
    ("3,08\n", "3,09\n", "amount_check_failed"),
    ("+0,28000", "+0,29000", "amount_check_failed"),
    ("+3,08\n", "+3,09\n", "amount_check_failed"),
    ("COMMISSION : +0,00", "COMMISSION : +1,00", "amount_check_failed"),
    ("CRED. IMPOT : +0,00", "CRED. IMPOT : +1,00", "amount_check_failed"),
    ("11\n", "11\n                        TVA : +1,00\n", "amount_check_failed"),
    ("QUANTITE : -11\n", "", "notice_unreadable"),
])
def test_capital_repayment_rejects_altered_payment(old, new, error, monkeypatch, caplog):
    head, row = capital_repayment_text().split("AMORTISSEMENT PARTIEL")
    assert old in row
    code, _, written = run_notices(monkeypatch, {1: head + "AMORTISSEMENT PARTIEL" + row.replace(old, new, 1)},
                                   dry_run=False)
    assert code == 1 and written == []
    assert f"{error} document=1" in caplog.text


def test_capital_repayment_rejects_a_positive_amount_in_the_debit_column(monkeypatch, caplog):
    text = capital_repayment_text()
    line = next(line for line in text.splitlines() if "AMORTISSEMENT PARTIEL" in line)
    debit = next(line for line in text.splitlines() if "Débit (€)" in line).index("Débit (€)")
    debit_row = line[:debit] + "3,08"
    code, _, written = run_notices(monkeypatch, {1: text.replace(line, debit_row)}, dry_run=False)
    assert code == 1 and written == []
    assert "amount_check_failed document=1" in caplog.text


@pytest.mark.parametrize(("old", "new", "isin"), [
    ("AMORTISSEMENT PARTIEL", "AMORTISSEMENT INCONNU", "NL0013654783"),
    ("NL0013654783", "FR0000000001", "FR0000000001"),
])
def test_capital_repayment_exact_label_and_security_gate(old, new, isin):
    notice = notices.parse_text(capital_repayment_text().replace(old, new))
    assert [(stop.code, stop.isin) for stop in notice.stops] == [("unknown_operation", isin)]


@pytest.mark.parametrize(("credit", "expected"), [("10,00", False), ("10,01", True)])
def test_capital_repayment_threshold_is_nonblocking_and_redacted(credit, expected, monkeypatch, caplog):
    from ghostfolio_boursedirect_sync import config, notify

    sent = []
    monkeypatch.setattr(config, "load_notification_config", lambda: object())
    monkeypatch.setattr(notify, "send_notification",
                        lambda _, title, body: sent.append((title, body)) or "sent")
    head, row = capital_repayment_text().split("AMORTISSEMENT PARTIEL")
    derived = (row.replace(" 3,08\n", credit + "\n", 1).replace("QUANTITE : -11", "QUANTITE : -1")
               .replace("+0,28000", f"+{credit}000").replace("BRUT : +3,08", f"BRUT : +{credit}"))
    text = head + "AMORTISSEMENT PARTIEL" + derived
    ledger = []
    code, _, written = run_notices(monkeypatch, {1: text, 2: text}, dry_run=False, ledger=ledger)
    assert code == 0 and len(written) == 2
    assert bool(sent) is expected
    if expected:
        title, body = sent[0]
        assert title == "ghostfolio-boursedirect-sync: user action required"
        assert body == ("Action required: capital_repayment_review count=1. "
                        "Verify the payment form against the Bourse Direct notice.")
        assert "Cycle result: success with user action required" in caplog.text

    sent.clear()
    caplog.clear()
    code, _, written = run_notices(monkeypatch, {1: text, 2: text}, dry_run=False, ledger=ledger)
    assert code == 0 and written == [] and sent == []
    assert "Cycle result: success with user action required" not in caplog.text


def test_capital_repayment_cash_counts_the_credit_once():
    from datetime import date

    from ghostfolio_boursedirect_sync import cash
    from ghostfolio_boursedirect_sync.models import Statement

    notice = notices.parse_text(capital_repayment_text())
    opening, closing = date(2026, 11, 1), date(2026, 11, 30)
    statement = Statement("TESTACCOUNT", opening, Decimal("100.00"), closing, Decimal("100.00"), ())

    result = cash.calculate([statement], [notice, notice], "TESTACCOUNT")
    assert result.amount == Decimal("136.08")
    assert result.notices == 1


def test_real_division_rows_do_not_hide_the_independent_coupon():
    notice = notices.parse_text(corporate_text())
    coupon, = notice.trades
    assert coupon.type == "DIVIDEND"
    assert (coupon.quantity, coupon.unit_price, coupon.fee) == (Decimal(1), Decimal(10), Decimal(0))
    assert [(row.code, row.isin) for row in notice.stops] == [
        ("share_count_change", "FR0000000002"), ("share_count_change", "FR0000000002")]


def run_notices(monkeypatch, texts, done=(), *, dry_run=True, ledger=None, drop_readback_notes=False, symbols=None):
    from ghostfolio_boursedirect_sync import app, config, ghostfolio, paperless
    from ghostfolio_boursedirect_sync.models import ActivityIndex, Settings

    settings = Settings("http://ghostfolio.test", "Example PEA", "TESTACCOUNT",
                        "http://paperless.test", "offline", "offline", None, "", "done & checked", dry_run)
    monkeypatch.setattr(config, "load", lambda: settings)
    monkeypatch.setattr(paperless, "document_ids", lambda _: list(texts))
    monkeypatch.setattr(paperless, "original_pdf", lambda _, doc: str(doc).encode())
    monkeypatch.setattr(notices, "extract_text", lambda pdf: texts[int(pdf)])
    monkeypatch.setattr(paperless, "done_document_ids", lambda _: set(done))
    monkeypatch.setattr(ghostfolio, "exchange_token", lambda _: "offline")
    monkeypatch.setattr(ghostfolio, "find_account", lambda *_: "target")
    monkeypatch.setattr(ghostfolio, "read_activities", lambda *_: ActivityIndex((), {}, {}))
    resolved, written = [], []
    symbols = symbols or {"NL0013654783": "PRX.AS", "FR0000000001": "EXAMPLE.PA"}
    isins = {symbol: isin for isin, symbol in symbols.items()}

    def lookup(*args):
        resolved.append(args[-1])
        return symbols.get(args[-1], "EXAMPLE.PA")

    monkeypatch.setattr(ghostfolio, "lookup_symbol", lookup)
    if ledger is None:
        monkeypatch.setattr(ghostfolio, "import_activities", lambda _, token, rows: written.extend(rows))
    else:
        import json
        from types import SimpleNamespace

        def post(url, **kwargs):
            assert url == "http://ghostfolio.test/api/v1/import"
            for row in json.loads(kwargs["data"], parse_float=Decimal)["activities"]:
                written.append(row)
                comment = row["comment"].partition("\n")[0] if drop_readback_notes else row["comment"]
                ledger.append({**row, "comment": comment, "id": f"created-{len(ledger)}", "assetProfile": {
                    "symbol": row["symbol"], "dataSource": "YAHOO", "isin": isins[row["symbol"]]}})
            return SimpleNamespace(status_code=201)

        monkeypatch.setattr(ghostfolio, "read_activities", lambda *_: ghostfolio.index_existing_activities(
            {"count": len(ledger), "activities": ledger}))
        monkeypatch.setattr(ghostfolio.requests, "post", post)
    return app.main(), resolved, written


def reidentified_notice_texts():
    # Treat both rows as ordinary coupons so the extra row changes the namespace.
    payment_label = "AMORTISSEMENT PARTIEL"
    expanded = capital_repayment_text()
    original, _ = expanded.split(f"   03/12/2026           {payment_label}", 1)
    return original, expanded.replace(payment_label, "COUPONS".ljust(len(payment_label)), 1)


@pytest.mark.parametrize("dry_run", [False, True], ids=["import", "simulation"])
def test_reidentified_coupon_is_withheld_while_the_extra_row_is_selected(dry_run, monkeypatch, caplog):
    original, expanded = reidentified_notice_texts()
    ledger = []
    code, _, written = run_notices(monkeypatch, {1: original}, dry_run=False, ledger=ledger)
    assert code == 0 and [row["symbol"] for row in written] == ["EXAMPLE.PA"]
    old_comment = written[0]["comment"]

    caplog.clear()
    caplog.set_level("INFO")
    code, _, written = run_notices(monkeypatch, {1: expanded}, dry_run=dry_run, ledger=ledger)

    assert code == 1 and "possible_duplicate" in caplog.text
    assert "symbol=PRX.AS" in caplog.text and "symbol=EXAMPLE.PA" not in caplog.text
    assert [row["symbol"] for row in written] == ([] if dry_run else ["PRX.AS"])
    assert len(ledger) == (1 if dry_run else 2) and ledger[0]["comment"] == old_comment
    if dry_run:
        assert "Summary: simulated=1 duplicates=0" in caplog.text


def test_reidentified_guard_preserves_unchanged_notice_duplicate(monkeypatch, caplog):
    original, _ = reidentified_notice_texts()
    ledger = []
    code, _, written = run_notices(monkeypatch, {1: original}, dry_run=False, ledger=ledger)
    assert code == 0 and len(written) == 1

    caplog.clear()
    caplog.set_level("INFO")
    code, _, written = run_notices(monkeypatch, {1: original}, dry_run=False, ledger=ledger)

    assert code == 0 and written == []
    assert "Summary: simulated=0 duplicates=1" in caplog.text
    assert "possible_duplicate" not in caplog.text


def test_reidentified_guard_preserves_identical_row_ranks(monkeypatch, caplog):
    original, _ = reidentified_notice_texts()
    repeated = original + original[original.index("   03/12/2026"):]
    ledger = []
    code, _, written = run_notices(monkeypatch, {1: repeated}, dry_run=False, ledger=ledger)
    assert code == 0 and len({row["comment"] for row in written}) == 2

    # Keep one occurrence to check that its current marker cannot block the other.
    missing = ledger.pop()
    code, _, written = run_notices(monkeypatch, {1: repeated}, dry_run=False, ledger=ledger)
    assert code == 0 and [row["comment"] for row in written] == [missing["comment"]]

    caplog.clear()
    caplog.set_level("INFO")
    code, _, written = run_notices(monkeypatch, {1: repeated}, dry_run=False, ledger=ledger)

    assert code == 0 and written == []
    assert "Summary: simulated=0 duplicates=2" in caplog.text
    assert "possible_duplicate" not in caplog.text


def test_reidentified_guard_leaves_a_manual_match_as_a_duplicate(monkeypatch, caplog):
    original, expanded = reidentified_notice_texts()
    ledger = []
    code, _, written = run_notices(monkeypatch, {1: original}, dry_run=False, ledger=ledger)
    assert code == 0 and len(written) == 1
    imported, = ledger
    code, _, written = run_notices(monkeypatch, {1: expanded}, dry_run=False, ledger=ledger)
    assert code == 1 and [row["symbol"] for row in written] == ["PRX.AS"]
    ledger.append({**imported, "id": "manual-coupon", "comment": "manual coupon",
                   "assetProfile": {"symbol": "EXAMPLE.PA", "dataSource": "YAHOO", "isin": "FR0000000001"}})

    caplog.clear()
    caplog.set_level("INFO")
    code, _, written = run_notices(monkeypatch, {1: expanded}, dry_run=False, ledger=ledger)

    assert code == 0 and written == []
    assert "Summary: simulated=0 duplicates=2" in caplog.text
    assert "possible_duplicate" not in caplog.text


def test_reidentified_guard_holds_both_rows_with_two_stale_markers(monkeypatch, caplog):
    original, expanded = reidentified_notice_texts()
    coupon = original[original.index("   03/12/2026"):]
    imported = []
    code, _, written = run_notices(monkeypatch, {1: expanded + coupon}, dry_run=False, ledger=imported)
    assert code == 0 and len(written) == 3
    ledger = [row for row in imported if row["symbol"] == "EXAMPLE.PA"]
    assert len(ledger) == 2

    caplog.clear()
    code, _, written = run_notices(monkeypatch, {1: original + coupon}, dry_run=False, ledger=ledger)

    assert code == 1 and written == []
    assert caplog.messages.count("possible_duplicate") == 2


def test_reidentified_guard_keeps_current_marker_and_holds_the_other_row(monkeypatch, caplog):
    original, _ = reidentified_notice_texts()
    repeated = original + original[original.index("   03/12/2026"):]
    current = []
    code, _, written = run_notices(monkeypatch, {1: repeated}, dry_run=False, ledger=current)
    assert code == 0 and len(written) == 2
    ledger = []
    code, _, written = run_notices(monkeypatch, {1: original}, dry_run=False, ledger=ledger)
    assert code == 0 and len(written) == 1
    ledger.append({**current[0], "id": "current-coupon"})

    caplog.clear()
    caplog.set_level("INFO")
    code, _, written = run_notices(monkeypatch, {1: repeated}, dry_run=False, ledger=ledger)

    assert code == 1 and written == []
    assert "Summary: simulated=0 duplicates=1" in caplog.text
    assert caplog.messages.count("possible_duplicate") == 1


@pytest.mark.parametrize(("copies", "manual_date", "expected", "duplicates", "blocked"), [
    (2, "2025-02-03T00:00:00+00:00", 0, 2, 0),
    (3, "2025-02-03T00:00:00+00:00", 1, 1, 2),
    (2, "2025-02-04T00:00:00+00:00", 1, 1, 1),
], ids=["exact-coverage", "too-few-activities", "nearby-manual-date"])
def test_reidentified_guard_reconciles_identical_rows_after_manual_record(
    copies, manual_date, expected, duplicates, blocked, monkeypatch, caplog,
):
    original = (FIXTURES / "pdf_buy.txt").read_text()
    buy = original[original.index("   03/02/2025"):]
    repeated = original + buy * (copies - 1)
    symbols = {"FR0000120271": "EXAMPLE.PA"}
    ledger = []
    code, _, written = run_notices(monkeypatch, {1: original}, dry_run=False, ledger=ledger, symbols=symbols)
    assert code == 0 and len(written) == 1

    caplog.clear()
    code, _, written = run_notices(monkeypatch, {1: repeated}, dry_run=False, ledger=ledger, symbols=symbols)
    assert code == 1 and written == []
    assert caplog.messages.count("possible_duplicate") == copies

    imported, = ledger
    ledger.append({**imported, "id": "manual-buy", "comment": "manual buy", "date": manual_date})
    caplog.clear()
    caplog.set_level("INFO")
    code, _, written = run_notices(monkeypatch, {1: repeated}, dry_run=False, ledger=ledger, symbols=symbols)

    assert code == expected and written == [] and len(ledger) == 2
    assert f"Summary: simulated=0 duplicates={duplicates}" in caplog.text
    assert caplog.messages.count("possible_duplicate") == blocked


def test_same_isin_division_blocks_coupon_even_when_its_document_is_read_last(monkeypatch, caplog):
    import logging

    text = corporate_text().replace("FR0000000002", "FR0000000001")
    coupon, divisions = text.split("   09/07/2026           DIVISION", 1)
    divisions = "  COMPTE N° TEST ACCOUNTEUR PEA\n   09/07/2026           DIVISION" + divisions
    with caplog.at_level(logging.INFO):
        code, resolved, written = run_notices(monkeypatch, {1: coupon, 2: divisions})
    assert code == 1
    assert resolved == written == []
    assert "share_count_change document=2" in caplog.text
    assert "type=DIVIDEND" not in caplog.text


def test_done_tag_clears_only_its_documents_stops_and_keeps_coupon(monkeypatch, caplog):
    import logging

    text = corporate_text().replace("FR0000000002", "FR0000000001")
    with caplog.at_level(logging.INFO):
        code, resolved, written = run_notices(monkeypatch, {1: text}, done={1})
    assert code == 0
    assert resolved == ["FR0000000001"] and written == []
    assert "share_count_change" not in caplog.text
    assert "type=DIVIDEND" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.INFO):
        code, resolved, written = run_notices(monkeypatch, {1: text, 2: text}, done={1})
    assert code == 1 and resolved == written == []
    assert "share_count_change document=2" in caplog.text
    assert "share_count_change document=1" not in caplog.text
    assert "type=DIVIDEND" not in caplog.text


def test_unknown_without_isin_reports_failure_and_keeps_independent_rows(monkeypatch, caplog):
    import logging

    text = corporate_text().replace("DIVISION", "PRIVATE UNKNOWN LABEL").replace("FR0000000002", "")
    with caplog.at_level(logging.INFO):
        code, resolved, written = run_notices(monkeypatch, {1: text}, dry_run=False)
    assert code == 1
    assert resolved == ["FR0000000001"]
    assert len(written) == 1 and written[0].type == "DIVIDEND"
    assert "unknown_operation document=1" in caplog.text
    assert "PRIVATE UNKNOWN LABEL" not in caplog.text
    assert "created=1" in caplog.text


def test_stop_in_other_account_cannot_block_selected_accounts_security(monkeypatch, caplog):
    import logging

    text = corporate_text().replace("FR0000000002", "FR0000000001")
    coupon, divisions = text.split("   09/07/2026           DIVISION", 1)
    divisions = "  COMPTE N° OTHER ACCOUNTEUR PEA\n   09/07/2026           DIVISION" + divisions
    with caplog.at_level(logging.INFO):
        code, resolved, _ = run_notices(monkeypatch, {1: coupon, 2: divisions})
    assert code == 0 and resolved == ["FR0000000001"]
    assert "share_count_change" not in caplog.text
    assert "other_account_notices=1" in caplog.text


def test_done_tag_does_not_clear_unknown_fields(monkeypatch, caplog):
    code, resolved, written = run_notices(monkeypatch, {
        1: corporate_text().replace("QUANTITE", "UNKNOWN FIELD")}, done={1}, dry_run=False)
    assert code == 1 and resolved == written == []
    assert "notice_unreadable" in caplog.text


@pytest.mark.parametrize("fixture,old,new,custody", [
    ("pdf_sell_custody.txt", "VENTE ETRANGER", "VENTE INCONNUE", 1),
    ("pdf_coupon.txt", "COUPONS", "COUPONS ETRANGER", 0),
])
def test_unrecognized_operation_is_a_stop_not_a_trade(fixture, old, new, custody):
    text = (FIXTURES / fixture).read_text().replace(old, new)
    notice = notices.parse_text(text)
    assert notice.trades == () and notice.custody_fees == custody
    assert [(s.code, s.isin) for s in notice.stops] == [("unknown_operation", "FR0000000002")]


def test_done_tag_query_uses_exact_configured_name_and_complete_pages(monkeypatch):
    import json
    from unittest.mock import Mock

    import requests

    from ghostfolio_boursedirect_sync import paperless
    from ghostfolio_boursedirect_sync.models import Settings

    settings = Settings("http://ghostfolio.test", "Example PEA", "TESTACCOUNT",
                        "http://paperless.test", "offline", "offline", None, "", "done & checked", True)
    get = Mock(side_effect=[Mock(status_code=200, json=lambda: {
        "count": 2, "next": None, "results": [{"id": 6, "name": "DONE & CHECKED"},
                                                  {"id": 7, "name": "done & checked"}]}),
        Mock(status_code=200, json=lambda: {
        "count": 2, "next": "http://untrusted.test/", "results": [{"id": 1}]}),
        Mock(status_code=200, json=lambda: {"count": 2, "next": None, "results": [{"id": 2}]})])
    monkeypatch.setattr(requests, "get", get)
    assert paperless.done_document_ids(settings) == {1, 2}
    assert get.call_args_list[0].args == ("http://paperless.test/api/tags/",)
    assert get.call_args_list[0].kwargs["params"] == {"name__iexact": "done & checked", "page": 1}
    for page, call in enumerate(get.call_args_list[1:], 1):
        assert call.args == ("http://paperless.test/api/documents/",)
        assert call.kwargs["params"] == {
            "custom_field_query": json.dumps(["Source", "exact", "Bourse Direct"]),
            "tags__id__all": "7", "page": page}
        assert call.kwargs["allow_redirects"] is False


def test_cleared_coupon_cannot_reimport_a_legacy_dividend_three_days_away():
    from ghostfolio_boursedirect_sync import ghostfolio, sync

    notice = notices.parse_text(corporate_text())
    coupon = sync.activity(notice.trades[0], {"FR0000000001": "EXAMPLE.PA"}, "target", "TESTACCOUNT",
                           sync.notice_namespace(notice), 0)
    ledger = ghostfolio.index_existing_activities({"count": 1, "activities": [{
        "id": "legacy", "accountId": "target", "date": "2026-07-12T00:00:00Z",
        "type": "DIVIDEND", "quantity": Decimal(2), "unitPrice": Decimal(5), "fee": 0,
        "currency": "EUR", "comment": "", "assetProfile": {
            "symbol": "EXAMPLE.PA", "dataSource": "YAHOO", "isin": "FR0000000001"}}]})
    selected = sync.select_account_activities([coupon], ledger)
    assert selected.activities == ()
    assert selected.duplicates == 1 and selected.errors == ()


def test_unknown_operation_with_isin_blocks_across_notices(monkeypatch, caplog):
    import logging

    text = corporate_text().replace("FR0000000002", "FR0000000001").replace("DIVISION", "UNSEEN OPERATION")
    coupon, unknown = text.split("   09/07/2026           UNSEEN OPERATION", 1)
    unknown = "  COMPTE N° TEST ACCOUNTEUR PEA\n   09/07/2026           UNSEEN OPERATION" + unknown
    for documents in ({1: coupon, 2: unknown}, {2: unknown, 1: coupon}):
        caplog.clear()
        with caplog.at_level(logging.INFO):
            code, resolved, written = run_notices(monkeypatch, documents, dry_run=False)
        assert code == 1 and resolved == written == []
        assert "unknown_operation document=2" in caplog.text
        assert "type=DIVIDEND" not in caplog.text


def test_untagged_real_notice_keeps_other_security_importable(monkeypatch, caplog):
    import logging

    with caplog.at_level(logging.INFO):
        code, resolved, written = run_notices(monkeypatch, {1: corporate_text()}, dry_run=False)
    assert code == 1 and resolved == ["FR0000000001"]
    assert len(written) == 1 and written[0].type == "DIVIDEND"
    assert "share_count_change document=1" in caplog.text
    assert "created=1" in caplog.text


def test_done_unknown_rows_do_not_suppress_the_valid_coupon(monkeypatch, caplog):
    import logging

    text = corporate_text().replace("DIVISION", "UNSEEN OPERATION")
    with caplog.at_level(logging.INFO):
        code, resolved, _ = run_notices(monkeypatch, {1: text}, done={1})
    assert code == 0 and resolved == ["FR0000000001"]
    assert "unknown_operation" not in caplog.text
    assert "type=DIVIDEND" in caplog.text


def test_unavailable_done_tag_evidence_stops_before_target_access(monkeypatch, caplog):
    from unittest.mock import Mock

    from ghostfolio_boursedirect_sync import app, config, ghostfolio, paperless
    from ghostfolio_boursedirect_sync.models import Settings

    settings = Settings("http://ghostfolio.test", "Example PEA", "TESTACCOUNT",
                        "http://paperless.test", "offline", "offline", None, "", "done", False)
    monkeypatch.setattr(config, "load", lambda: settings)
    monkeypatch.setattr(paperless, "document_ids", lambda _: [1])
    monkeypatch.setattr(paperless, "original_pdf", lambda *_: b"offline PDF boundary")
    monkeypatch.setattr(notices, "extract_text", lambda _: corporate_text())
    monkeypatch.setattr(paperless, "done_document_ids", Mock(side_effect=RuntimeError("paperless_unreachable")))
    target = Mock(side_effect=AssertionError("target must not be accessed"))
    monkeypatch.setattr(ghostfolio, "exchange_token", target)
    assert app.main() == 1
    assert "paperless_unreachable" in caplog.text
    target.assert_not_called()


def test_real_attribution_is_an_unknown_operation_with_a_security():
    # June 8 retained PDF: identifiers and security name anonymized, label unchanged.
    text = (FIXTURES / "pdf_unknown_attribution.txt").read_text()
    notice = notices.parse_text(text)
    assert notice.trades == ()
    assert [(s.code, s.isin) for s in notice.stops] == [("unknown_operation", "FR0000000002")]


def test_single_space_before_division_isin_still_blocks_the_security(monkeypatch, caplog):
    text = corporate_text().replace("FR0000000002", "FR0000000001")
    text = text.replace("DIVISION                             FR", "DIVISION FR")
    notice = notices.parse_text(text)
    assert [(s.code, s.isin) for s in notice.stops] == [
        ("share_count_change", "FR0000000001"), ("share_count_change", "FR0000000001")]
    code, resolved, written = run_notices(monkeypatch, {1: text}, dry_run=False)
    assert code == 1 and resolved == written == []


def test_usd_dividend_is_not_an_exact_match_for_a_eur_coupon():
    from ghostfolio_boursedirect_sync import ghostfolio, sync

    notice = notices.parse_text(corporate_text())
    coupon = sync.activity(notice.trades[0], {"FR0000000001": "EXAMPLE.PA"}, "target", "TESTACCOUNT",
                           sync.notice_namespace(notice), 0)
    ledger = ghostfolio.index_existing_activities({"count": 1, "activities": [{
        "id": "usd", "accountId": "target", "date": coupon.date,
        "type": "DIVIDEND", "quantity": 1, "unitPrice": 10, "fee": 0,
        "currency": "USD", "comment": "", "assetProfile": {
            "symbol": "EXAMPLE.PA", "dataSource": "YAHOO", "isin": "FR0000000001"}}]})
    selected = sync.select_account_activities([coupon], ledger)
    assert selected.activities == ()
    assert selected.duplicates == 0 and selected.errors == ("possible_duplicate",)


@pytest.mark.parametrize("tax_row", [
    "03/02/2025 TAXE TRANSACT FINANCIERES 0,31",
    "03/02/2025 taxe transact financieres 0,31",
    "03/02/2025 TAXE TRANSACT FINANCIERES  invalid",
])
def test_malformed_known_ttf_blocks_all_writes(tax_row, monkeypatch, caplog):
    # Explicit malformed-row alteration of the real anonymized BUY text.
    # This is a parser regression, not evidence for a real TTF notice.
    text = (FIXTURES / "pdf_buy.txt").read_text() + "\n" + tax_row + "\n"
    with pytest.raises(RuntimeError, match="^notice_unreadable$"):
        notices.parse_text(text)
    code, resolved, written = run_notices(monkeypatch, {1: text}, dry_run=False)
    assert code == 1 and resolved == written == []
    assert "notice_unreadable document=1" in caplog.text
    assert "unknown_operation" not in caplog.text
