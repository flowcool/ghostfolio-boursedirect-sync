"""Cash behavior from anonymized retained statements and notices; HTTP is mocked."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests
from test_folder_source import folder_cycle
from test_pdf_buy import settings as settings

from ghostfolio_boursedirect_sync import (
    app,
    cash,
    config,
    ghostfolio,
    notices,
    statements,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("value, expected", [(None, False), ("0", False), ("1", True)])
def test_cash_setting(settings, monkeypatch, value, expected):
    monkeypatch.delenv("CASH_BALANCE", raising=False)
    if value is not None:
        monkeypatch.setenv("CASH_BALANCE", value)
    assert config.load().cash_balance is expected


@pytest.mark.parametrize("value", ["", "yes", "true", " 1", "01", "2"])
def test_invalid_cash_setting_before_services(settings, monkeypatch, caplog, value):
    monkeypatch.setenv("CASH_BALANCE", value)
    acquire = Mock(side_effect=AssertionError("service access"))
    monkeypatch.setattr(app.notice_source, "acquire", acquire)
    assert app.main() == 1
    assert "invalid_configuration CASH_BALANCE" in caplog.text
    acquire.assert_not_called()


def test_cash_uses_checked_net_including_coupon_and_ttf():
    statement = statements.parse_text((FIXTURES / "pdf_statement.txt").read_text())
    buy = notices.parse_text((FIXTURES / "pdf_buy.txt").read_text() +
        "\n03/02/2025 TAXE TRANSACT FINANCIERES FR0000120271  0.30\n")
    coupon = notices.parse_text((FIXTURES / "pdf_coupon.txt").read_text())
    result = cash.calculate([statement], [buy, coupon, buy], "TESTACCOUNT")
    # 925.00 - 103.00 - .30 + 4.86; coupon gross is 5.72, not net.
    assert result.amount == Decimal("826.56")
    assert result.closing_date == date(2025, 1, 31)
    assert result.notices == 2


def account_response(balance="0.00", **changes):
    body = {"id": "target", "currency": "EUR", "name": "Example PEA", "platformId": None,
            "balance": Decimal(balance), "comment": "private", "tags": [{"id": "tag"}], **changes}
    return Mock(status_code=200, content=ghostfolio.decimal_json(body).encode())


def test_cash_read_recovers_after_three_transport_failures(settings, monkeypatch, caplog):
    get = Mock(side_effect=[
        requests.ReadTimeout("private transport detail"),
        requests.ConnectionError("private transport detail"),
        requests.ReadTimeout("private transport detail"),
        account_response("0"),
    ])
    put = Mock()
    sleep = Mock()
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "put", put)
    monkeypatch.setattr(ghostfolio.time, "sleep", sleep)

    assert ghostfolio.update_cash_balance(replace(settings, dry_run=True), "token", "target",
                                          Decimal("228.66")) == "simulated"
    assert [call.kwargs["timeout"] for call in get.call_args_list] == [(10, 120)] * 4
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2, 4]
    assert "cash account" in caplog.text
    assert "private transport detail" not in caplog.text
    put.assert_not_called()


@pytest.mark.parametrize("dry, stored, result, writes", [
    (True, "0", "simulated", 0), (True, "228.66", "unchanged", 0),
    (False, "228.66", "unchanged", 0), (False, "0", "updated", 1)])
def test_cash_http_exact_dto_and_readback(settings, monkeypatch, dry, stored, result, writes):
    get = Mock(side_effect=[account_response(stored), account_response("228.66")])
    put = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "put", put)
    assert ghostfolio.update_cash_balance(replace(settings, dry_run=dry), "token", "target", Decimal("228.66")) == result
    assert put.call_count == writes
    assert get.call_count == 1 + writes
    if writes:
        assert json.loads(put.call_args.kwargs["data"], parse_float=Decimal) == {
            "balance": Decimal("228.66"), "currency": "EUR", "id": "target",
            "name": "Example PEA", "platformId": None}
        assert put.call_args.kwargs["allow_redirects"] is False
        assert put.call_args.args[0] == "http://ghostfolio.test/api/v1/account/target"


@pytest.mark.parametrize("dry", ["0", "1"])
@pytest.mark.parametrize("broken", [False, True])
def test_cash_runs_after_imports_and_does_not_block_them(settings, monkeypatch, tmp_path, caplog, dry, broken):
    source, post, _ = folder_cycle(settings, monkeypatch, tmp_path, CASH_BALANCE=1, DRY_RUN=dry)
    (source / "buy.pdf").write_bytes((FIXTURES / "pdf_buy.txt").read_bytes())
    text = (FIXTURES / "pdf_statement.txt").read_text()
    (source / "statement.pdf").write_text(text.replace("925,00", "925,01") if broken else text)
    def update(*args):
        assert post.call_count == (1 if dry == "0" else 0)
        assert args[-1] == Decimal("822.00")
        return "simulated" if dry == "1" else "updated"
    cash_update = Mock(side_effect=update)
    monkeypatch.setattr(ghostfolio, "update_cash_balance", cash_update)
    with caplog.at_level("INFO"):
        assert app.main() == 0
    assert post.call_count == (1 if dry == "0" else 0)
    assert cash_update.call_count == (0 if broken else 1)
    assert f"cash={'unavailable' if broken else 'simulated' if dry == '1' else 'updated'}" in caplog.text
    if broken:
        assert "Cycle result: success with user action required" in caplog.text
        assert "Action required: cash_unavailable" not in caplog.text  # notifications disabled
        assert "cash_unavailable:" in caplog.text
        assert "statement_position=1; statement validation failed" in caplog.text
        assert "cash_unavailable: source evidence failed" in caplog.text
    else:
        assert "Cash: statement=2025-01-31 later_notices=1 proposed=822.00 EUR" in caplog.text
    assert "EXAMPLE HOLDER" not in caplog.text
    assert "Solde au" not in caplog.text


@pytest.mark.parametrize("change", [
    {"currency": "USD"}, {"balance": None}, {"balance": True}, {"balance": "0"},
    {"name": None}, {"platformId": 4}, {"id": "other"}])
def test_invalid_account_blocks_cash_only(settings, monkeypatch, change):
    body = json.loads(account_response().content, parse_float=Decimal)
    body.update(change)
    monkeypatch.setattr(requests, "get", Mock(return_value=Mock(status_code=200,
        content=ghostfolio.decimal_json(body).encode())))
    put = Mock()
    monkeypatch.setattr(requests, "put", put)
    with pytest.raises(RuntimeError, match="^cash_unavailable$"):
        ghostfolio.update_cash_balance(replace(settings, dry_run=False), "token", "target", Decimal("228.66"))
    put.assert_not_called()


@pytest.mark.parametrize("failure", ["before_write", "timeout", "redirect", "http", "readback", "read_timeout", "bad_json"])
def test_cash_uncertainty_never_resends(settings, monkeypatch, failure):
    after = account_response("228.67") if failure == "readback" else account_response("228.66")
    if failure == "bad_json":
        after = Mock(status_code=200, content=b"private invalid response")
    failed_reads = [requests.ReadTimeout("private")] * 4
    reads = failed_reads if failure == "before_write" else [account_response()]
    if failure == "read_timeout":
        reads += failed_reads
    elif failure not in ("before_write", "timeout", "redirect", "http"):
        reads.append(after)
    get = Mock(side_effect=reads)
    put = Mock(side_effect=requests.Timeout("private") if failure == "timeout" else None,
               return_value=Mock(status_code=302 if failure == "redirect" else 500 if failure == "http" else 200))
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "put", put)
    monkeypatch.setattr(ghostfolio.time, "sleep", Mock())
    code = "ghostfolio_unreachable" if failure == "before_write" else "cash_unavailable"
    with pytest.raises(RuntimeError, match=f"^{code}$"):
        ghostfolio.update_cash_balance(replace(settings, dry_run=False), "token", "target", Decimal("228.66"))
    assert put.call_count == (0 if failure == "before_write" else 1)
    assert get.call_count == len(reads)


@pytest.mark.parametrize("case", ["missing", "broken_chain", "other", "only", "failed_write"])
def test_statement_selection_and_cash_failure_are_independent(settings, monkeypatch, tmp_path, caplog, case):
    source, post, _ = folder_cycle(settings, monkeypatch, tmp_path, CASH_BALANCE=1, DRY_RUN=0)
    if case != "only":
        (source / "buy.pdf").write_bytes((FIXTURES / "pdf_buy.txt").read_bytes())
    text = (FIXTURES / "pdf_statement.txt").read_text()
    if case != "missing":
        (source / "statement.pdf").write_text(text)
    if case == "broken_chain":
        # Individually reconciled, but opening 1000 != previous closing 925.
        (source / "second.pdf").write_text(text.replace("31/01/2025", "28/02/2025")
            .replace("31/12/2024", "31/01/2025").replace("03/01/2025", "03/02/2025")
            .replace("06/01/2025", "06/02/2025"))
    if case == "other":
        # The other account is ignored before its inconsistent amounts are read.
        (source / "other.pdf").write_text(text.replace("TEST ACCOUNT", "OTHER ACCOUNT").replace("925,00", "bad"))
    update = Mock(return_value="updated", side_effect=RuntimeError("cash_unavailable") if case == "failed_write" else None)
    monkeypatch.setattr(ghostfolio, "update_cash_balance", update)
    errors = set()
    with caplog.at_level("INFO"):
        assert app.run_sync(errors) == 0
    assert post.call_count == (0 if case == "only" else 1)
    assert update.call_count == int(case in ("other", "only", "failed_write"))
    assert errors == ({"cash_unavailable"} if case in ("missing", "broken_chain", "failed_write") else set())
    if case == "failed_write":
        assert "cash_unavailable: account update or readback failed" in caplog.text
    if case == "broken_chain":
        assert "cash_unavailable: statement and notice calculation failed" in caplog.text
    if case == "other":
        assert "other_account_statements=1" in caplog.text
    if case == "only":
        assert update.call_args.args[-1] == Decimal("925.00")


def test_latest_statement_boundary_account_and_decimal_precision():
    from decimal import localcontext
    statement = statements.parse_text((FIXTURES / "pdf_statement.txt").read_text())
    buy = notices.parse_text((FIXTURES / "pdf_buy.txt").read_text())
    ignored = replace(buy, account_ref="OTHER")
    boundary = replace(buy, trades=(replace(buy.trades[0], date=statement.closing_date),))
    with localcontext() as context:
        context.prec = 2
        result = cash.calculate([statement, statement, replace(statement, account_ref="OTHER")],
                                [buy, ignored, boundary], "TESTACCOUNT")
    assert result.amount == Decimal("822.00")
    assert result.notices == 1


def test_cash_failure_notification_is_user_action():
    from ghostfolio_boursedirect_sync import outcome
    assert "cash_unavailable" not in outcome.FAILURE_CODES
    assert outcome.notification_summary({"cash_unavailable"}).startswith("Action required: cash_unavailable.")


@pytest.mark.parametrize("row_date, blocked", [
    ("30/01/2025", False), ("31/01/2025", False), ("01/10/2026", True),
])
@pytest.mark.parametrize("dry_run", [True, False])
def test_custody_fee_date_gates_cash(settings, monkeypatch, tmp_path, caplog, row_date, blocked, dry_run):
    source, post, _ = folder_cycle(settings, monkeypatch, tmp_path, CASH_BALANCE=1, DRY_RUN=int(dry_run))
    custody = (FIXTURES / "pdf_custody.txt").read_text().replace("01/10/2026", row_date)
    (source / "custody.pdf").write_text(custody)
    (source / "statement.pdf").write_bytes((FIXTURES / "pdf_statement.txt").read_bytes())
    get = Mock(side_effect=[account_response(), account_response("925.00")])
    put = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "put", put)
    errors = set()
    actions = {}
    with caplog.at_level("INFO"):
        assert app.run_sync(errors, actions=actions) == 0
    assert errors == ({"cash_unavailable"} if blocked else set())
    assert actions == {}
    assert get.call_count == (0 if blocked else 1 if dry_run else 2)
    assert put.call_count == int(not blocked and not dry_run)
    if put.called:
        assert json.loads(put.call_args.kwargs["data"], parse_float=Decimal)["balance"] == Decimal("925.00")
    assert f"cash={'unavailable' if blocked else 'simulated' if dry_run else 'updated'}" in caplog.text
    assert any(record.levelname == "INFO" and record.message.startswith("custody_fee_ignored ")
               for record in caplog.records)
    post.assert_not_called()


@pytest.mark.parametrize("dry_run", [True, False])
def test_inferred_zero_brokerage_does_not_block_cash(settings, monkeypatch, tmp_path, caplog, dry_run):
    source, post, _ = folder_cycle(settings, monkeypatch, tmp_path, CASH_BALANCE=1, DRY_RUN=int(dry_run))
    (source / "buy.pdf").write_bytes((FIXTURES / "pdf_buy_no_brokerage.txt").read_bytes())
    (source / "statement.pdf").write_bytes((FIXTURES / "pdf_statement.txt").read_bytes())
    get = Mock(side_effect=[account_response(), account_response("887.98")])
    put = Mock(return_value=Mock(status_code=200))
    monkeypatch.setattr(requests, "get", get)
    monkeypatch.setattr(requests, "put", put)
    errors = set()
    actions = {}
    with caplog.at_level("INFO"):
        assert app.run_sync(errors, actions=actions) == 0
    assert errors == set()
    assert actions == {}
    assert any(record.levelname == "INFO" and record.message.startswith("brokerage_zero_inferred ")
               for record in caplog.records)
    assert "Cash: statement=2025-01-31 later_notices=1 proposed=887.98 EUR" in caplog.text
    assert f"cash={'simulated' if dry_run else 'updated'}" in caplog.text
    assert get.call_count == (1 if dry_run else 2)
    assert post.call_count == int(not dry_run)
    if dry_run:
        put.assert_not_called()
    else:
        put.assert_called_once()
        assert json.loads(put.call_args.kwargs["data"], parse_float=Decimal)["balance"] == Decimal("887.98")


@pytest.mark.parametrize("row_date, blocked", [
    ("30/01/2025", False), ("31/01/2025", False), ("08/06/2026", True),
])
@pytest.mark.parametrize("dry_run", [True, False])
def test_historical_stopped_row_date_gates_cash(settings, monkeypatch, caplog, row_date, blocked, dry_run):
    from test_import_cutoff import run_cycle

    stopped = (FIXTURES / "pdf_unknown_attribution.txt").read_text().replace("08/06/2026", row_date)
    post, _ = run_cycle(settings, monkeypatch, {
        1: stopped,
        2: (FIXTURES / "pdf_statement.txt").read_text(),
    }, cash_balance=True, dry_run=dry_run)
    update = Mock(return_value="simulated" if dry_run else "updated")
    monkeypatch.setattr(ghostfolio, "update_cash_balance", update)
    errors = set()
    with caplog.at_level("INFO"):
        assert app.run_sync(errors) == 0
    assert errors == ({"cash_unavailable"} if blocked else set())
    assert update.call_count == int(not blocked)
    if not blocked:
        assert update.call_args.args[-1] == Decimal("925.00")
    post.assert_not_called()


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("case", ["covered_stop", "later_stop", "review_approval"])
def test_action_errors_gate_cash_independently_of_selection(
    settings, monkeypatch, tmp_path, caplog, selected, dry_run, case,
):
    source, post, _ = folder_cycle(settings, monkeypatch, tmp_path, CASH_BALANCE=1, DRY_RUN=int(dry_run))
    (source / "statement.pdf").write_bytes((FIXTURES / "pdf_statement.txt").read_bytes())
    if case != "review_approval":
        stopped = (FIXTURES / "pdf_unknown_attribution.txt").read_text()
        if case == "covered_stop":
            stopped = stopped.replace("08/06/2026", "31/01/2025")
        (source / "stopped.pdf").write_text(stopped)
    if selected:
        (source / "buy.pdf").write_bytes((FIXTURES / "pdf_buy.txt").read_bytes())
    update = Mock()
    monkeypatch.setattr(ghostfolio, "update_cash_balance", update)
    errors = {"review_approval"} if case == "review_approval" else set()
    with caplog.at_level("INFO"):
        assert app.run_sync(errors) == int(case != "review_approval")
    expected = {"review_approval"} if case == "review_approval" else {"unknown_operation"}
    if case == "later_stop":
        expected.add("cash_unavailable")
        assert "unaccounted rows after statement closing" in caplog.text
    else:
        assert f"Cash blocked: {'review_approval' if case == 'review_approval' else 'unknown_operation'}" in caplog.text
    assert errors == expected
    assert "cash=unavailable" in caplog.text
    assert post.call_count == int(selected and not dry_run)
    update.assert_not_called()


def test_later_orphan_ttf_prevents_partial_cash():
    statement = statements.parse_text((FIXTURES / "pdf_statement.txt").read_text())
    text = (FIXTURES / "pdf_buy.txt").read_text().splitlines()[0]
    orphan = notices.parse_text(text + "\n03/02/2025 TAXE TRANSACT FINANCIERES FR0000120271  0.30\n")
    with pytest.raises(RuntimeError, match="^cash_unavailable$"):
        cash.calculate([statement], [orphan], "TESTACCOUNT")


def test_sell_cash_and_latest_statement():
    first = statements.parse_text((FIXTURES / "pdf_statement.txt").read_text())
    second = replace(first, opening_date=first.closing_date, closing_date=date(2025, 2, 28),
                     opening_balance=first.closing_balance, closing_balance=Decimal("850.00"))
    buy = notices.parse_text((FIXTURES / "pdf_buy.txt").read_text())
    sale = notices.parse_text((FIXTURES / "pdf_sell_custody.txt").read_text())
    # BUY is inside the latest period. SELL net is 1123.30, custody fee excluded.
    result = cash.calculate([second, first], [buy, sale], "TESTACCOUNT")
    assert result.amount == Decimal("1973.30")
    assert result.notices == 1


def test_uncertain_activity_stops_before_cash(settings, monkeypatch, tmp_path, caplog):
    source, post, _ = folder_cycle(settings, monkeypatch, tmp_path, CASH_BALANCE=1, DRY_RUN=0)
    (source / "buy.pdf").write_bytes((FIXTURES / "pdf_buy.txt").read_bytes())
    (source / "statement.pdf").write_bytes((FIXTURES / "pdf_statement.txt").read_bytes())
    post.side_effect = RuntimeError("import_unconfirmed")
    update = Mock()
    monkeypatch.setattr(ghostfolio, "update_cash_balance", update)
    errors = set()
    with caplog.at_level("INFO"):
        assert app.run_sync(errors) == 1
    assert errors == {"import_unconfirmed"}
    assert "Cash phase not attempted: activity phase did not complete" in caplog.text
    update.assert_not_called()


def test_cash_transport_failure_identifies_the_phase(settings, monkeypatch, tmp_path, caplog):
    source, post, _ = folder_cycle(settings, monkeypatch, tmp_path, CASH_BALANCE=1, DRY_RUN=1)
    (source / "buy.pdf").write_bytes((FIXTURES / "pdf_buy.txt").read_bytes())
    (source / "statement.pdf").write_bytes((FIXTURES / "pdf_statement.txt").read_bytes())
    monkeypatch.setattr(ghostfolio, "read_cash_account",
                        Mock(side_effect=ghostfolio.GhostfolioAccessError("ghostfolio_unreachable")))
    put = Mock()
    monkeypatch.setattr(requests, "put", put)

    errors = set()
    with caplog.at_level("INFO"):
        assert app.run_sync(errors) == 1
    assert errors == {"ghostfolio_unreachable"}
    assert "Cash: account update or readback failed" in caplog.text
    assert "Cash phase not attempted" not in caplog.text
    assert "ghostfolio_unreachable document=" not in caplog.text
    post.assert_not_called()
    put.assert_not_called()


def test_cash_ignores_creation_cutoff_and_duplicates(settings, monkeypatch, tmp_path):
    source, post, _ = folder_cycle(settings, monkeypatch, tmp_path, CASH_BALANCE=1,
                                   IMPORT_CREATE_FROM="2025-02-04", DRY_RUN=0)
    (source / "buy.pdf").write_bytes((FIXTURES / "pdf_buy.txt").read_bytes())
    (source / "statement.pdf").write_bytes((FIXTURES / "pdf_statement.txt").read_bytes())
    update = Mock(return_value="unchanged")
    monkeypatch.setattr(ghostfolio, "update_cash_balance", update)
    assert app.run_sync(set()) == 0
    post.assert_not_called()
    assert update.call_args.args[-1] == Decimal("822.00")


@pytest.mark.parametrize("document_date, cash_allowed, exit_code", [
    (date(2026, 8, 6), True, 0), (date(2026, 9, 29), True, 0),
    (date(2026, 9, 30), False, 0), (date(2026, 10, 1), False, 1),
    (None, False, 1),
])
def test_unreadable_cash_boundary_keeps_activity_gate(settings, monkeypatch, caplog,
                                                     document_date, cash_allowed, exit_code):
    from test_import_cutoff import run_cycle
    from ghostfolio_boursedirect_sync import paperless

    statement = (FIXTURES / "pdf_statement.txt").read_text().replace(
        "31/12/2024", "31/08/2026").replace("31/01/2025", "30/09/2026").replace(
        "03/01/2025", "03/09/2026").replace("06/01/2025", "06/09/2026")
    post, put = run_cycle(settings, monkeypatch, {
        1: (FIXTURES / "pdf_cutoff_unreadable.txt").read_text(),
        2: statement,
    }, cash_balance=True, dry_run=False)
    monkeypatch.setattr(paperless, "document_date", lambda *_: document_date)
    update = Mock(return_value="updated")
    monkeypatch.setattr(ghostfolio, "update_cash_balance", update)
    errors = set()
    with caplog.at_level("INFO"):
        assert app.run_sync(errors) == exit_code
    assert errors == (set() if cash_allowed else {"notice_unreadable"} if exit_code else {"cash_unavailable"})
    assert update.call_count == int(cash_allowed)
    if cash_allowed:
        assert update.call_args.args[-1] == Decimal("925.00")
    assert "unreadable_notices=1" in caplog.text
    assert f"cash={'updated' if cash_allowed else 'unavailable'}" in caplog.text
    post.assert_not_called()
    put.assert_not_called()


def test_folder_unreadable_keeps_all_writes_blocked(settings, monkeypatch, tmp_path):
    source, post, put = folder_cycle(settings, monkeypatch, tmp_path, CASH_BALANCE=1, DRY_RUN=0)
    (source / "statement.pdf").write_bytes((FIXTURES / "pdf_statement.txt").read_bytes())
    (source / "2020-01-01.pdf").write_bytes((FIXTURES / "pdf_cutoff_unreadable.txt").read_bytes())
    update = Mock()
    monkeypatch.setattr(ghostfolio, "update_cash_balance", update)
    assert app.run_sync(set()) == 1
    update.assert_not_called()
    post.assert_not_called()
    put.assert_not_called()
