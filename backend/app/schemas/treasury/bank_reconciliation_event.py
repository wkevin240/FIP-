from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class BankReceiptMatchProposalCreate(BaseModel):
    receipt_id: str = Field(min_length=1, max_length=255)
    idempotency_key: str = Field(min_length=1, max_length=255)

    model_config = ConfigDict(extra="forbid")

    @field_validator("receipt_id", "idempotency_key")
    @classmethod
    def trim_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value


class BankReceiptMatchConfirmCreate(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=255)

    model_config = ConfigDict(extra="forbid")

    @field_validator("idempotency_key")
    @classmethod
    def trim_idempotency_key(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("idempotency_key must not be blank")
        return value


class BankReceiptMatchReasonCreate(BankReceiptMatchConfirmCreate):
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def trim_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("reason must not be blank")
        return value


class BankReconciliationEventResponse(BaseModel):
    id: str
    organization_id: str
    bank_transaction_id: str
    receipt_id: str
    event_sequence: int
    event_type: Literal["PROPOSED", "CONFIRMED", "REJECTED", "REVERSED"]
    previous_event_id: str | None
    actor_id: str
    idempotency_key: str
    occurred_at: datetime
    reason: str | None
    matching_basis: Literal["REFERENCE_AMOUNT_DATE", "AMOUNT_DATE"] | None
    evidence: dict[str, Any] | None

    model_config = ConfigDict(extra="forbid")
