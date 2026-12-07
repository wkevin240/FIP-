from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


ReconciliationWorklistStatus = Literal[
    "NOT_APPLICABLE",
    "UNMATCHED",
    "PROPOSAL_PENDING",
    "REJECTED",
    "CONFIRMED_NOT_LINKED",
    "LINKED_TO_POSTED_ENTRY",
    "LINKED_ENTRY_REVERSED",
    "REVERSED",
    "INTEGRITY_CONFLICT",
]


class BankReconciliationWorklistItem(BaseModel):
    bank_transaction_id: str
    source_import_id: str
    transaction_date: date
    value_date: date | None
    amount: Decimal
    currency_code: str
    description: str
    reference: str | None
    external_id: str
    status: ReconciliationWorklistStatus
    latest_event_id: str | None
    latest_event_type: Literal["PROPOSED", "CONFIRMED", "REJECTED", "REVERSED"] | None
    latest_event_at: datetime | None
    receipt_id: str | None
    latest_ledger_link_id: str | None
    journal_entry_id: str | None
    journal_entry_status: Literal["DRAFT", "POSTED", "REVERSED"] | None
    blockers: list[str]

    model_config = ConfigDict(extra="forbid")


class BankReconciliationWorklistResponse(BaseModel):
    organization_id: str
    treasury_bank_account_id: str
    limit: int
    item_count: int
    next_cursor: str | None
    items: list[BankReconciliationWorklistItem]

    model_config = ConfigDict(extra="forbid")


class BankReconciliationWorklistStatusTotal(BaseModel):
    status: ReconciliationWorklistStatus
    transaction_count: int
    signed_amount: Decimal

    model_config = ConfigDict(extra="forbid")


class BankReconciliationWorklistSummaryResponse(BaseModel):
    organization_id: str
    treasury_bank_account_id: str
    currency_code: str
    start_date: date | None
    end_date: date | None
    transaction_count: int
    inflow_count: int
    outflow_count: int
    inflow_amount: Decimal
    outflow_amount: Decimal
    net_movement: Decimal
    status_totals: list[BankReconciliationWorklistStatusTotal]

    model_config = ConfigDict(extra="forbid")



class BankReconciliationPortfolioAccountSummaryResponse(BaseModel):
    treasury_bank_account_id: str
    bank_name: str | None
    account_name: str
    currency_code: str
    is_active: bool
    transaction_count: int
    inflow_count: int
    outflow_count: int
    inflow_amount: Decimal
    outflow_amount: Decimal
    net_movement: Decimal
    status_totals: list[BankReconciliationWorklistStatusTotal]

    model_config = ConfigDict(extra="forbid")


class BankReconciliationPortfolioSummaryResponse(BaseModel):
    organization_id: str
    start_date: date | None
    end_date: date | None
    account_count: int
    accounts: list[BankReconciliationPortfolioAccountSummaryResponse]

    model_config = ConfigDict(extra="forbid")
