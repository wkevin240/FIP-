from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.schemas.treasury.bank_reconciliation_event import (
    BankReconciliationEventResponse,
)


class BankReconciliationLedgerLinkStatus(BaseModel):
    id: str
    reconciliation_event_id: str
    journal_entry_id: str
    journal_entry_status: Literal["DRAFT", "POSTED", "REVERSED"]
    link_sequence: int
    previous_link_id: str | None
    actor_id: str
    linked_at: datetime

    model_config = ConfigDict(extra="forbid")


class BankTransactionReconciliationStatusResponse(BaseModel):
    organization_id: str
    treasury_bank_account_id: str
    bank_transaction_id: str
    transaction_date: date
    amount: Decimal
    currency_code: str
    external_id: str
    reference: str | None
    status: Literal[
        "UNMATCHED",
        "PROPOSAL_PENDING",
        "REJECTED",
        "CONFIRMED_NOT_LINKED",
        "LINKED_TO_POSTED_ENTRY",
        "LINKED_ENTRY_REVERSED",
        "REVERSED",
    ]
    latest_event: BankReconciliationEventResponse | None
    latest_ledger_link: BankReconciliationLedgerLinkStatus | None

    model_config = ConfigDict(extra="forbid")
