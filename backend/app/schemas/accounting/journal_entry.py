from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.accounting.journal_entry import JournalEntryStatus


class JournalEntryLineCreate(BaseModel):
    account_id: str = Field(min_length=1)
    description: str | None = None
    debit: Decimal = Field(default=Decimal("0.00"), ge=0)
    credit: Decimal = Field(default=Decimal("0.00"), ge=0)

    @field_validator("account_id")
    @classmethod
    def validate_account_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("account_id must not be blank")
        return value


class JournalEntryCreate(BaseModel):
    fiscal_period_id: str = Field(min_length=1)
    entry_date: date
    reference: str | None = None
    description: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1, max_length=255)
    lines: list[JournalEntryLineCreate] = Field(min_length=2)

    @field_validator("description", "idempotency_key")
    @classmethod
    def validate_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value


class JournalEntryReverse(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=255)
    request_id: str | None = Field(default=None, min_length=36, max_length=36)
    entry_date: date | None = None
    reference: str | None = None
    description: str | None = None

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("idempotency_key must not be blank")
        return value

    @field_validator("request_id")
    @classmethod
    def validate_request_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return str(UUID(value))
        except ValueError as exc:
            raise ValueError("request_id must be a UUID") from exc

    @field_validator("reference", "description")
    @classmethod
    def validate_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None


class JournalEntryReversalRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)

    model_config = ConfigDict(extra="forbid")

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("A non-blank reversal reason is required")
        return normalized


class JournalEntryReversalDecision(BaseModel):
    approve: bool
    reason: str = Field(min_length=1, max_length=1000)
    reversal: JournalEntryReverse | None = None

    model_config = ConfigDict(extra="forbid")

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("A non-blank decision reason is required")
        return normalized

    @model_validator(mode="after")
    def validate_reversal_payload(self):
        if self.approve and self.reversal is None:
            raise ValueError("An approved reversal decision requires a reversal payload")
        if not self.approve and self.reversal is not None:
            raise ValueError("A rejected reversal decision must not include a reversal payload")
        return self


class JournalEntryReversalEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    journal_entry_id: str
    sequence_number: int
    request_id: str
    event_type: str
    reason: str
    actor_id: str
    created_at: datetime | None = None


class JournalEntryReversalLifecycleResponse(BaseModel):
    journal_entry_id: str
    journal_status: JournalEntryStatus
    lifecycle_status: str
    reversal_journal_entry_id: str | None = None
    events: list[JournalEntryReversalEventResponse]




class JournalEntryLineResponse(JournalEntryLineCreate):
    id: str
    line_number: int
    model_config = ConfigDict(from_attributes=True)


class JournalEntryResponse(BaseModel):
    id: str
    organization_id: str
    fiscal_period_id: str
    entry_date: date
    reference: str | None
    description: str
    status: JournalEntryStatus
    idempotency_key: str
    created_by: str | None
    posted_at: datetime | None
    posted_by: str | None
    reversal_of_id: str | None
    lines: list[JournalEntryLineResponse]
    model_config = ConfigDict(from_attributes=True)



class JournalEntryReversalDecisionResponse(BaseModel):
    event: JournalEntryReversalEventResponse
    reversal: JournalEntryResponse | None = None
