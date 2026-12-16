"""Immutable records. Money stays Decimal through the simulation boundary."""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict


@dataclass(frozen=True)
class Settings:
    ghost_host: str
    ghost_account_name: str
    bd_account_ref: str
    paperless_url: str
    paperless_token: str = field(repr=False)
    ghost_token: str | None = field(repr=False)
    ghost_access_token: str | None = field(repr=False)
    mapping_file: str
    paperless_done_tag: str
    dry_run: bool
    activity_review_file: str = ""
    activity_reconciliation: str = "off"
    timezone: str = ""
    notice_coverage: bool = False
    import_create_from: date | None = None
    notice_dir: str = ""
    notice_waiver_file: str = ""
    notice_waivers: tuple[tuple[str, str], ...] = ()
    cash_balance: bool = False


@dataclass(frozen=True)
class LegacyNoticeEvidence:
    account_ref: str
    fields: tuple[tuple[str, str], ...]
    occurrence: int


@dataclass(frozen=True)
class Trade:
    date: date
    isin: str
    quantity: Decimal
    unit_price: Decimal
    fee: Decimal
    type: Literal["BUY", "SELL", "DIVIDEND"] = "BUY"
    brokerage: Decimal | None = None
    legacy: LegacyNoticeEvidence | None = field(default=None, compare=False, hash=False, repr=False)
    net_cash: Decimal | None = field(default=None, compare=False, hash=False, repr=False)
    operation_label: Literal["AMORTISSEMENT PARTIEL", "DIVIDENDE OPTIONNEL"] | None = None


@dataclass(frozen=True)
class TTF:
    date: date
    isin: str
    amount: Decimal


@dataclass(frozen=True)
class NoticeStop:
    code: Literal["share_count_change", "unknown_operation", "amount_check_failed"]
    isin: str | None
    date: date | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Notice:
    account_ref: str
    trades: tuple[Trade, ...]
    custody_fee_dates: tuple[date, ...] = ()
    inferred_brokerages: int = 0
    ttf_rows: tuple[TTF, ...] = ()
    stops: tuple[NoticeStop, ...] = ()

    @property
    def custody_fees(self) -> int:
        return len(self.custody_fee_dates)


@dataclass(frozen=True)
class StatementMovement:
    date: date
    amount: Decimal


@dataclass(frozen=True)
class Statement:
    account_ref: str
    opening_date: date
    opening_balance: Decimal
    closing_date: date
    closing_balance: Decimal
    movements: tuple[StatementMovement, ...]


@dataclass(frozen=True)
class CashBalance:
    closing_date: date
    notices: int
    amount: Decimal


@dataclass(frozen=True)
class Activity:
    account_id: str
    symbol: str
    date: str
    quantity: Decimal
    unit_price: Decimal
    fee: Decimal
    comment: str
    type: str = "BUY"
    currency: str = "EUR"
    data_source: str = "YAHOO"
    isin: str | None = None
    brokerage: Decimal | None = None
    legacy: LegacyNoticeEvidence | None = field(default=None, compare=False, hash=False, repr=False)


@dataclass(frozen=True)
class ExistingActivity:
    id: str
    account_id: str
    date: datetime
    type: str
    quantity: Decimal
    unit_price: Decimal
    fee: Decimal
    currency: str
    symbol: str
    data_source: str
    comment: str
    isin: str | None
    active: bool
    tags: tuple[str, ...] = ()
    comment_is_null: bool = False


@dataclass(frozen=True)
class ActivityIndex:
    rows: tuple[ExistingActivity, ...]
    identities: dict[str, tuple[ExistingActivity, ...]]
    positions: dict[tuple[str, str], Decimal]
    raw_rows: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class Selection:
    activities: tuple[Activity, ...]
    duplicates: int
    errors: tuple[str, ...]


@dataclass(frozen=True)
class ReviewResult:
    held: set[str]
    blocked_accounts: set[str]
    corrected: int
    migrations: int
    codes: set[str]
    counts: dict[str, int]


class ReviewStatus(StrEnum):
    PENDING = "pending"
    CHANGED_EVIDENCE = "changed evidence; approval cleared"
    REJECTED = "rejected association"
    CHANGED_ASSOCIATION = "association changed; rejection cleared"
    SOURCE_UNAVAILABLE = "source unavailable"
    TARGET_UNAVAILABLE = "target missing or unavailable"
    REJECTED_TARGET_ABSENT = "rejected target absent"
    COMPETING = "Competing source or destination candidates; pair held"
    UNRESOLVED = "unresolved request; account writes blocked"
    WOULD_CORRECT = "would correct"
    DEFERRED = "automatic work deferred"


ReviewProposal = TypedDict("ReviewProposal", {
    "key": str,
    "source account": str,
    "source event": str,
    "destination account": str,
    "activity id": str,
    "match reason": str,
    "current values": dict[str, object],
    "proposed values": dict[str, object],
    "changed fields": list[str],
    "status": str,
    "approve": object,
    "actionable": bool,
    "binding": str,
    "date context": str,
    "review revision": str,
    "section": NotRequired[str],
    "evidence level": NotRequired[str],
    "execution path": NotRequired[str],
    "automatic eligible": NotRequired[bool],
    "profile": NotRequired[str],
    "numeric evidence": NotRequired[dict[str, object]],
    "profile date context": NotRequired[dict[str, object]],
    "ttf eligible": NotRequired[bool],
    "source evidence": NotRequired[object],
    "diagnostic differences": NotRequired[dict[str, object]],
    "rejection binding": NotRequired[str | None],
    "rejected": NotRequired[bool],
    "rejection cooldown": NotRequired[int],
    "recognized claim": NotRequired[bool],
    "first eligible": NotRequired[str | None],
    "queue position": NotRequired[int],
    "remaining eligible runs": NotRequired[int],
})


ReviewJournalEntry = TypedDict("ReviewJournalEntry", {
    "source event": str,
    "destination account": str,
    "activity id": str,
    "host": str,
    "binding": str,
    "before": dict[str, object],
    "after": dict[str, object],
    "request": dict[str, object],
    "status": Literal["pending", "confirmed"],
    "verified result": dict[str, object] | None,
    "proposal key": str,
    "review revision": str,
    "authority": NotRequired[str],
    "eligibility": NotRequired[dict[str, object]],
})


class ReviewJournal(TypedDict):
    version: int
    entries: dict[str, ReviewJournalEntry]


class ReviewDocument(TypedDict):
    version: int
    proposals: dict[str, ReviewProposal]
    consistent: NotRequired[dict[str, object]]
    groups: NotRequired[dict[str, object]]
    summary: NotRequired[dict[str, object]]


class ReviewState(TypedDict):
    path: Path
    journal_path: Path
    inputs: list[Path]
    lock: int
    original: bytes | None
    journal_original: bytes | None
    document: ReviewDocument
    journal: ReviewJournal
    state_path: Path
    state_original: bytes | None
    evidence: dict[str, Any]


DocumentReference = int | str


@dataclass(frozen=True)
class SourceDocument:
    reference: DocumentReference
    pdf: bytes | None
    digest: str
    code: str = ""
    copies: int = 1


@dataclass(frozen=True)
class FolderSnapshot:
    documents: tuple[SourceDocument, ...]
    files: int
    ignored: int
    evidence: tuple[tuple[str, tuple[int, ...], str], ...]
    root: tuple[int, ...]


@dataclass(frozen=True)
class Source:
    documents: tuple[SourceDocument, ...]
    snapshot: FolderSnapshot | None = None
