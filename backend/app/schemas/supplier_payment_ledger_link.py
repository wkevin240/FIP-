from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SupplierPaymentBankReconciliationLedgerLinkCreate(BaseModel):
    journal_entry_id: str = Field(min_length=1, max_length=255)
    idempotency_key: str = Field(min_length=1, max_length=255)

    model_config = ConfigDict(extra="forbid")

    @field_validator("journal_entry_id", "idempotency_key")
    @classmethod
    def trim_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value


class SupplierPaymentBankReconciliationLedgerLinkResponse(BaseModel):
    id: str
    organization_id: str
    supplier_payment_id: str
    bank_transaction_id: str
    reconciliation_event_id: str
    journal_entry_id: str
    journal_entry_status: Literal["DRAFT", "POSTED", "REVERSED"]
    link_sequence: int
    previous_link_id: str | None
    actor_id: str
    idempotency_key: str
    linked_at: datetime
    evidence: dict[str, Any]

    model_config = ConfigDict(extra="forbid")
