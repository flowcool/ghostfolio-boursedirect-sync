"""Parse observed trade/custody PDF layouts, using legacy parse_contract_note labels.

The source-specific PDF extractor is the approved pdftotext -layout mechanism.
No holder data or raw text crosses the logging boundary.
"""

import re
import subprocess
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, DecimalException, localcontext
from typing import Final, Literal

from ghostfolio_boursedirect_sync.models import (
    TTF,
    LegacyNoticeEvidence,
    Notice,
    NoticeStop,
    Trade,
)
from ghostfolio_boursedirect_sync.sync import canonical_decimal

NUMBER = r"[+-]?(?:[1-9][0-9]{0,2}(?: [0-9]{3})+|[0-9]+)(?:[,.][0-9]+)?"
ISIN = r"[A-Z]{2}[A-Z0-9]{9}[0-9]"
CAPITAL_REPAYMENT_LABEL: Final = "AMORTISSEMENT PARTIEL"
CAPITAL_REPAYMENT_ISIN = "NL0013654783"
CAPITAL_REPAYMENT_ROW = re.compile(
    rf"^\s*\d{{2}}/\d{{2}}/\d{{4}}\s+{CAPITAL_REPAYMENT_LABEL}\s+{CAPITAL_REPAYMENT_ISIN}\b"
)
CAPITAL_REPAYMENT_HEADER = re.compile(
    rf"{CAPITAL_REPAYMENT_ROW.pattern}\s+.+?\s{{2,}}({NUMBER})\s*$"
)
OPTIONAL_DIVIDEND_LABEL: Final = "DIVIDENDE OPTIONNEL"
REINVESTMENT_ROW = re.compile(
    rf"^\s*\d{{2}}/\d{{2}}/\d{{4}}\s+(?:{OPTIONAL_DIVIDEND_LABEL}\b|"
    r"ESPECES SUR OST(?=\s+(?:\S+\s+)?REINVESTISSEMENT(?:\s{2,}|\s*$)))"
)
CASH_COLUMN_HEADERS = re.compile(r"(Débit \(€\))[ \t]+(Crédit \(€\))")
HEADER = re.compile(
    rf"^\s*(\d{{2}}/\d{{2}}/\d{{4}})\s+(ACHAT (?:ETRANGER|COMPTANT)|VENTE (?:ETRANGER|COMPTANT)|COUPONS)\s+"
    rf"({ISIN})\s+.+?\s{{2,}}({NUMBER})\s*$"
)
CUSTODY_HEADER = re.compile(
    rf"^\s*(\d{{2}}/\d{{2}}/\d{{4}})\s+DROITS DE GARDE\s+.+?\s{{2,}}({NUMBER})\s*$"
)
TTF_HEADER = re.compile(
    rf"^\s*(\d{{2}}/\d{{2}}/\d{{4}})\s+TAXE TRANSACT FINANCIERES(?:\s+([A-Z]{{2}}[A-Z0-9]{{9}}[0-9]))?.*?\s{{2,}}({NUMBER})\s*$",
    re.I,
)
ACCOUNT = re.compile(
    r"\bCOMPTE\s+N[°º]\s*:?\s*([A-Z0-9 ]+?)EUR\s*(PEA-PME|PEA)\b", re.I
)
FIELD = rf"([A-Z][A-Z .]*?)\s*:\s*({NUMBER})"
FOOTER = re.compile(
    r"\s*(?:Sous réserve de bonne fin / Ce relevé ne constitue pas une facture|"
    r"Les montants des colonnes Débit et Crédit sont stipulés TVA Comprise|"
    r"Bourse Direct\s*,\s*SA au capital de .+)\s*"
)


class NoticeUnreadable(RuntimeError):
    """Fixed source diagnostic; follows IBKR ghostfolio.py:112 error typing."""

    def __init__(self, reason: Literal["missing_isin"]) -> None:
        super().__init__("notice_unreadable")
        self.notice_reason = reason


def extract_text(pdf: bytes) -> str:
    try:
        result = subprocess.run(
            ["pdftotext", "-layout", "-", "-"],
            input=pdf,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        )
        return result.stdout.decode("utf-8")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise RuntimeError("notice_unreadable") from None


def decimal(value: str) -> Decimal:
    try:
        parsed = Decimal(value.replace(" ", "").replace(",", "."))
    except DecimalException:
        raise RuntimeError("notice_unreadable") from None
    if not parsed.is_finite():
        raise RuntimeError("notice_unreadable")
    return parsed


def checked_fields(block: str, required: set[str], optional: set[str] | None = None) -> dict[str, Decimal]:
    """Reject unknown labels and partial numbers instead of guessing source fields."""
    values: dict[str, Decimal] = {}
    for line in block.splitlines():
        if not line.strip() or FOOTER.fullmatch(line):
            continue
        if re.fullmatch(
            r"\s*Heure Execution:\s*\d{2}:\d{2}:\d{2}\s+Lieu:.*", line
        ):
            continue
        if re.fullmatch(rf"\s*(?:{FIELD}\s*)+", line) is None:
            raise RuntimeError("notice_unreadable")
        for match in re.finditer(FIELD, line):
            label = match[1].strip()
            if label not in required | (optional or set()) or label in values:
                raise RuntimeError("notice_unreadable")
            values[label] = decimal(match[2])
    if not required <= values.keys():
        raise RuntimeError("notice_unreadable")
    return values


def checked_amounts(kind: Literal["BUY", "SELL", "DIVIDEND"], block: str, net: Decimal,
                    currency: str) -> dict[str, Decimal]:
    """BD adapter of DEGIRO sync.py:282: corroborate cash with source fields.

    Unlike DEGIRO, BD requires exact cent-rounded gross and cash, without tolerance.
    Coupon cash is authoritative; its gross price is not a net-price formula.
    """
    if kind == "DIVIDEND":
        fields = checked_fields(block, {"QUANTITE", "PX UN.BRUT", "BRUT", "COMMISSION"},
                                {"CRED. IMPOT", "TVA"})
    else:
        fields = checked_fields(block, {"QUANTITE", "COURS", "BRUT"}, {"COURTAGE", "TVA"})
        if "TVA" not in fields:
            raise RuntimeError("amount_check_failed" if "COURTAGE" not in fields else "notice_unreadable")
    if currency != "EUR" or not net.is_finite() or net <= 0 or fields.get("TVA", Decimal(0)) != 0:
        raise RuntimeError("amount_check_failed")
    if kind == "DIVIDEND":
        return fields
    inferred_brokerage = "COURTAGE" not in fields
    if inferred_brokerage:
        if kind != "BUY" or net != fields["BRUT"]:
            raise RuntimeError("amount_check_failed")
        fields["COURTAGE"] = Decimal(0)
    quantity, price, gross, fee, vat = (fields[key] for key in
                                       ("QUANTITE", "COURS", "BRUT", "COURTAGE", "TVA"))
    with localcontext() as context:
        context.prec = max(28, sum(len(format(v, "f")) for v in (*fields.values(), net)) + 8)
        if (
            (quantity <= 0 if kind == "BUY" else quantity >= 0)
            or min(price, gross) <= 0 or fee < 0
            or (quantity.copy_abs() * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) != gross
            or (gross + fee + vat if kind == "BUY" else gross - fee - vat) != net
        ):
            raise RuntimeError("amount_check_failed")
    return fields


def has_credit_amount(line: str, amount_start: int, columns: tuple[int, int] | None) -> bool:
    if columns is None:
        return False
    debit_column, credit_column = columns
    return amount_start >= credit_column and not line[debit_column:credit_column].strip()


def capital_repayment_amount(line: str, block: str, columns: tuple[int, int] | None) -> Decimal:
    header = CAPITAL_REPAYMENT_HEADER.fullmatch(line)
    if header is None or columns is None:
        raise RuntimeError("notice_unreadable")
    credit = decimal(header[1])
    fields = checked_amounts("DIVIDEND", block, credit, "EUR")
    quantity, price, gross = (fields[field] for field in ("QUANTITE", "PX UN.BRUT", "BRUT"))
    with localcontext() as context:
        context.prec = max(28, sum(len(format(value, "f")) for value in (quantity, price, gross, credit)) + 8)
        if (not has_credit_amount(line, header.start(1), columns)
                or price <= 0 or gross != credit
                or (quantity.copy_abs() * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) != gross
                or fields["COMMISSION"] != 0 or fields.get("CRED. IMPOT", Decimal(0)) != 0):
            raise RuntimeError("amount_check_failed")
    return credit


def append_optional_dividend_trades(
    rows_by_isin: dict[str, list[tuple[date, Decimal, dict[str, Decimal]]]],
    trades: list[Trade], stops: list[NoticeStop],
) -> None:
    for isin, rows in rows_by_isin.items():
        deliveries = [(debit, fields) for _, debit, fields in rows if fields]
        debits = [debit for _, debit, fields in rows if not fields]
        coupons = [trade for trade in trades
                   if trade.isin == isin and trade.type == "DIVIDEND" and trade.operation_label is None]
        if len(deliveries) != 1 or len(debits) != 1 or len(coupons) != 1:
            day = max([day for day, _, _ in rows] + [coupon.date for coupon in coupons])
            stops.append(NoticeStop("unknown_operation", isin, day))
            continue
        zero_debit, fields = deliveries[0]
        quantity, price, debit = fields["QUANTITE"], fields["COURS"], debits[0]
        day = coupons[0].date
        with localcontext() as context:
            context.prec = max(28, sum(len(format(value, "f")) for value in (quantity, price, debit)) + 8)
            if zero_debit != 0 or min(quantity, price, debit) <= 0 or quantity * price != debit:
                stops.append(NoticeStop("amount_check_failed", isin, day))
                continue
        trades.append(Trade(day, isin, quantity, price, Decimal(0), "BUY",
                            net_cash=debit.copy_negate(), operation_label=OPTIONAL_DIVIDEND_LABEL))


def legacy_evidence(account: str, kind: str, day: str, isin: str, block: str,
                    fields: dict[str, Decimal], net: Decimal,
                    occurrences: Counter[tuple[tuple[str, str], ...]]) -> LegacyNoticeEvidence | None:
    """Reproduce legacy-wip parse_contract_note/notice_identity inputs only.

    A PDF is sufficient only when every legacy hash input is explicit and its
    old amount rules pass. Historical ledger/v1 inputs remain unavailable.
    """
    if not account:
        return None
    source = {"kind": "COUPON" if kind == "DIVIDEND" else kind,
              "date": day, "isin": isin, "quantity": canonical_decimal(fields["QUANTITE"]),
              "debit": canonical_decimal(net if kind == "BUY" else Decimal(0)),
              "credit": canonical_decimal(Decimal(0) if kind == "BUY" else net)}
    if kind == "DIVIDEND":
        if fields["QUANTITE"] >= 0:
            return None
    else:
        executions = re.findall(r"Heure Execution:\s*([0-9]{2}:[0-9]{2}:[0-9]{2})\s+Lieu:", block)
        if len(executions) != 1 or re.search(r"\bCOURTAGE\s*:", block) is None:
            return None
        try:
            datetime.strptime(executions[0], "%H:%M:%S")
        except ValueError:
            return None
        with localcontext() as context:
            context.prec = max(28, sum(len(format(value, "f")) for value in fields.values()) + 8)
            if abs(fields["QUANTITE"]) * fields["COURS"] != fields["BRUT"]:
                return None
        source.update(execution_time=executions[0], unit_price=canonical_decimal(fields["COURS"]),
                      brokerage=canonical_decimal(fields["COURTAGE"]), vat=canonical_decimal(fields["TVA"]))
    signature = tuple(sorted(source.items()))
    occurrences[signature] += 1
    return LegacyNoticeEvidence(account, signature, occurrences[signature])


def parse_text(text: str) -> Notice:
    """Read the labelled identifier; EUR and account type are separate metadata."""
    # Observed pdftotext pages start with n/N. Remove only that page furniture,
    # before row blocks are formed; an unknown line inside a row still fails.
    text = "\n".join(re.sub(r"\A[ \t\r\n]*[0-9]+/[0-9]+[ \t]*(?:\r?\n|\Z)", "", page)
                     for page in text.split("\f"))
    account_lines = [line for line in text.splitlines() if re.search(r"\bCOMPTE\b", line, re.I)]
    labels = re.findall(r"\bCOMPTE\s+N[°º]", text, re.I)
    if len(labels) != 1 or len(account_lines) != 1:
        raise RuntimeError("notice_unreadable")
    match = ACCOUNT.search(account_lines[0])
    if match is None:
        raise RuntimeError("notice_unreadable")
    account_ref = match[1].replace(" ", "")
    # The old config admitted a contiguous identifier followed by PEA/PEA-PME.
    # Never guess how historical HTML normalized spaces inside an identifier.
    legacy_account = (f"{account_ref} {match[2].upper()}"
                      if match[1].strip() == account_ref else "")
    legacy_occurrences: Counter[tuple[tuple[str, str], ...]] = Counter()
    lines = text.splitlines()
    # An undated operation must not disappear in first-page furniture, regardless
    # of source. Paperless metadata exemptions apply only after parsing fails.
    for line in lines:
        if ((re.search(rf"\b{ISIN}\b", line)
                or re.search(r"\b(?:ACHAT (?:COMPTANT|ETRANGER)|VENTE (?:COMPTANT|ETRANGER)|COUPONS|"
                             r"TAXE TRANSACT FINANCIERES|DROITS DE GARDE|DIVISION|AMORTISSEMENT PARTIEL|"
                             r"DIVIDENDE OPTIONNEL|ESPECES SUR OST\s+(?:\S+\s+)?REINVESTISSEMENT)\b", line))
                and re.match(r"\s*\d{2}/\d{2}/\d{4}\s+", line) is None):
            raise RuntimeError("notice_unreadable")
    starts = [index for index, line in enumerate(lines)
              if re.match(r"\s*\d{2}/\d{2}/\d{4}\s+", line)]
    if not starts:
        raise RuntimeError("notice_unreadable")
    trades: list[Trade] = []
    stops: list[NoticeStop] = []
    custody_fee_dates: list[date] = []
    inferred_brokerages = 0
    ttf_rows: list[TTF] = []
    reinvestments: dict[str, list[tuple[date, Decimal, dict[str, Decimal]]]] = defaultdict(list)
    columns = None
    column_headers = [match for line in lines[:starts[0]]
                      if (match := CASH_COLUMN_HEADERS.search(line)) is not None]
    if len(column_headers) == 1:
        columns = (column_headers[0].start(1), column_headers[0].start(2))
    for rank, index in enumerate(starts):
        end = starts[rank + 1] if rank + 1 < len(starts) else len(lines)
        block = "\n".join(lines[index + 1:end])
        header = HEADER.fullmatch(lines[index])
        custody = CUSTODY_HEADER.fullmatch(lines[index])
        ttf = TTF_HEADER.fullmatch(lines[index])
        try:
            day = datetime.strptime(lines[index].strip()[:10], "%d/%m/%Y").date()
        except ValueError:
            raise RuntimeError("notice_unreadable") from None
        if CAPITAL_REPAYMENT_ROW.match(lines[index]):
            credit = capital_repayment_amount(lines[index], block, columns)
            trades.append(Trade(day, CAPITAL_REPAYMENT_ISIN, Decimal(1), credit, Decimal(0),
                                "DIVIDEND", net_cash=credit, operation_label=CAPITAL_REPAYMENT_LABEL))
            continue
        if (reinvestment := REINVESTMENT_ROW.match(lines[index])) is not None:
            if columns is None:
                raise RuntimeError("notice_unreadable")
            debit_column, credit_column = columns
            line = lines[index]
            security = re.fullmatch(rf"\s+({ISIN})\s+\S.*", line[reinvestment.end():debit_column])
            debit = line[debit_column:credit_column].strip()
            if security is None or re.fullmatch(NUMBER, debit) is None or line[credit_column:].strip():
                raise RuntimeError("notice_unreadable")
            delivery = reinvestment[0].endswith(OPTIONAL_DIVIDEND_LABEL)
            fields = checked_fields(block, {"QUANTITE", "COURS"} if delivery else set())
            reinvestments[security[1]].append((day, decimal(debit), fields))
            continue
        if custody is not None:
            if any(line.strip() and not FOOTER.fullmatch(line) for line in block.splitlines()):
                raise RuntimeError("notice_unreadable")
            custody_fee_dates.append(day)
            continue
        if ttf is not None:
            if any(line.strip() and not FOOTER.fullmatch(line) for line in block.splitlines()):
                raise RuntimeError("notice_unreadable")
            amount = decimal(ttf[3])
            if amount <= 0:
                raise RuntimeError("amount_check_failed")
            ttf_rows.append(TTF(day, ttf[2] or "", amount))
            continue
        if header is None:
            # BD adaptation of IBKR app.py:203-208: reject the affected security.
            # Unknown operation labels never cross the logging boundary.
            row = lines[index].strip()[10:].strip()
            if re.match(r"TAXE TRANSACT FINANCIERES\b", row, re.I):
                raise RuntimeError("notice_unreadable")
            isin = re.search(rf"\b{ISIN}\b", row)
            operation = row[:isin.start()].strip() if isin else re.split(r"\s{2,}", row)[0]
            if (operation == "COUPONS" and isin is None
                    and re.match(r"COUPONS\s+[A-Z]{2}[0-9]", row) is None):
                raise NoticeUnreadable("missing_isin")
            if not operation or operation in {
                "ACHAT COMPTANT", "ACHAT ETRANGER", "VENTE COMPTANT", "VENTE ETRANGER", "COUPONS",
                "DROITS DE GARDE",
            }:
                raise RuntimeError("notice_unreadable")
            division = operation == "DIVISION"
            checked_fields(block, {"QUANTITE"} if division else set(),
                           {"QUANTITE", "SORTIE DE", "ENTREE DE", "COURS", "BRUT", "COURTAGE",
                            "TVA", "PX UN.BRUT", "COMMISSION", "CRED. IMPOT"})
            stops.append(NoticeStop("share_count_change" if division else "unknown_operation",
                                    isin[0] if isin else None, day))
            continue
        kind: Literal["BUY", "SELL", "DIVIDEND"] = (
            "DIVIDEND" if header[2] == "COUPONS" else "BUY" if header[2].startswith("ACHAT") else "SELL"
        )
        if kind == "DIVIDEND" and not has_credit_amount(lines[index], header.start(4), columns):
            raise RuntimeError("amount_check_failed")
        fields = checked_amounts(kind, block, decimal(header[4]), "EUR")
        inferred_brokerages += int(kind == "BUY" and re.search(r"\bCOURTAGE\s*:", block) is None)
        trades.append(Trade(day, header[3],
                            Decimal(1) if kind == "DIVIDEND" else fields["QUANTITE"].copy_abs(),
                            decimal(header[4]) if kind == "DIVIDEND" else fields["COURS"],
                            Decimal(0) if kind == "DIVIDEND" else fields["COURTAGE"], kind,
                            None if kind == "DIVIDEND" else fields["COURTAGE"],
                            legacy_evidence(legacy_account, kind, day.isoformat(), header[3], block,
                                            fields, decimal(header[4]), legacy_occurrences),
                            decimal(header[4]).copy_negate() if kind == "BUY" else decimal(header[4])))
    append_optional_dividend_trades(reinvestments, trades, stops)
    return Notice(account_ref, tuple(trades), tuple(custody_fee_dates), inferred_brokerages, tuple(ttf_rows), tuple(stops))
