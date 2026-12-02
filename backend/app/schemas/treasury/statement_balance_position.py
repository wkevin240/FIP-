from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict


class StatementBalanceStatus(str, Enum):
    NO_IMPORTED_STATEMENT = "NO_IMPORTED_STATEMENT"
    BALANCE_NOT_PROVIDED = "BALANCE_NOT_PROVIDED"
    AMBIGUOUS_LATEST_STATEMENT = "AMBIGUOUS_LATEST_STATEMENT"
    SOURCE_EVIDENCE_UNAVAILABLE = "SOURCE_EVIDENCE_UNAVAILABLE"
    BALANCE_AVAILABLE = "BALANCE_AVAILABLE"


class TreasuryStatementBalanceAccount(BaseModel):
    bank_account_id: str
    ledger_account_id: str
    bank_name: str | None
    account_name: str
    currency_code: str
    candidate_import_id: str | None
    candidate_imported_at: datetime | None
    last_transaction_date: date | None
    candidate_format_version: str | None
    candidate_content_count: int | None
    candidate_source_available: bool
    source_content_hash: str | None
    reported_closing_balance: Decimal | None
    status: StatementBalanceStatus

    model_config = ConfigDict(extra="forbid")


class TreasuryStatementBalanceCurrencyTotal(BaseModel):
    currency_code: str
    known_reported_balance_total: Decimal | None
    active_bank_accounts: int
    accounts_with_balance: int
    coverage_complete: bool

    model_config = ConfigDict(extra="forbid")


class TreasuryStatementBalancePositionResponse(BaseModel):
    organization_id: str
    generated_at: datetime
    active_bank_accounts: int
    accounts_with_balance: int
    coverage_complete: bool
    currency_totals: list[TreasuryStatementBalanceCurrencyTotal]
    accounts: list[TreasuryStatementBalanceAccount]

    model_config = ConfigDict(extra="forbid")
