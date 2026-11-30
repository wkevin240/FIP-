from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.models.supplier_payment import SupplierPaymentMethod
from app.schemas.supplier_payment import SupplierPaymentBankReconciliationEventResponse


class SupplierPaymentReconciliationBankTransactionStatus(BaseModel):
    id: str
    treasury_bank_account_id: str
    transaction_date: date
    amount: Decimal
    currency_code: str
    external_id: str
    reference: str | None

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentReconciliationLedgerLinkStatus(BaseModel):
    id: str
    reconciliation_event_id: str
    journal_entry_id: str
    journal_entry_status: Literal["DRAFT", "POSTED", "REVERSED"]
    link_sequence: int
    previous_link_id: str | None
    actor_id: str
    linked_at: datetime

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentReconciliationStatusResponse(BaseModel):
    organization_id: str
    supplier_payment_id: str
    supplier_id: str
    supplier_code_snapshot: str | None
    supplier_name_snapshot: str | None
    payment_reference: str
    payment_date: date
    amount: Decimal
    currency_code: str
    payment_method: SupplierPaymentMethod
    payment_reversed: bool
    status: Literal[
        "NOT_APPLICABLE",
        "UNMATCHED",
        "PROPOSAL_PENDING",
        "REJECTED",
        "CONFIRMED_NOT_LINKED",
        "LINKED_TO_POSTED_ENTRY",
        "LINKED_ENTRY_REVERSED",
        "REVERSED",
    ]
    bank_transaction: SupplierPaymentReconciliationBankTransactionStatus | None
    latest_event: SupplierPaymentBankReconciliationEventResponse | None
    latest_ledger_link: SupplierPaymentReconciliationLedgerLinkStatus | None

    model_config = ConfigDict(extra="forbid")
