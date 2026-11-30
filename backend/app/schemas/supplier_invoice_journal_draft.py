from datetime import date, datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.accounting.journal_entry import JournalEntryResponse


class SupplierInvoiceJournalDraftCreate(BaseModel):
    coding_id: str = Field(min_length=1, max_length=255)
    fiscal_period_id: str = Field(min_length=1, max_length=255)
    entry_date: date

    @field_validator("coding_id", "fiscal_period_id")
    @classmethod
    def normalize_identifiers(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Identifier must not be blank")
        return normalized


class SupplierInvoiceJournalDraftResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    invoice_id: str
    coding_id: str
    journal_entry_id: str
    idempotency_key: str
    request_hash: str
    created_by: str
    created_at: datetime | None = None
    journal_entry: JournalEntryResponse


class SupplierInvoiceJournalDraftVoidRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("A non-blank reason is required")
        return normalized


class SupplierInvoiceJournalDraftVoidDecision(BaseModel):
    approve: bool
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("A non-blank decision reason is required")
        return normalized


class SupplierInvoiceJournalDraftVoidEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    draft_id: str
    sequence_number: int
    request_id: str
    event_type: str
    reason: str
    actor_id: str
    created_at: datetime | None = None


class SupplierInvoiceJournalDraftVoidLifecycleResponse(BaseModel):
    draft_id: str
    journal_entry_id: str
    journal_status: str
    lifecycle_status: str
    events: list[SupplierInvoiceJournalDraftVoidEventResponse]
