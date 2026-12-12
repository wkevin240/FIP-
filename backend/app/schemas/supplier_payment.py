import re
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.supplier_payment import SupplierPaymentMethod


class SupplierPaymentWorklistStatus(str, Enum):
    UNAPPLIED = "UNAPPLIED"
    PARTIALLY_ALLOCATED = "PARTIALLY_ALLOCATED"
    FULLY_ALLOCATED = "FULLY_ALLOCATED"
    REVERSED = "REVERSED"


class SupplierPaymentCreate(BaseModel):
    supplier_id: str = Field(min_length=1, max_length=128)
    payment_reference: str = Field(min_length=1, max_length=128)
    payment_date: date
    currency_code: str = Field(min_length=3, max_length=3)
    amount: Decimal = Field(gt=Decimal("0.00"), max_digits=20, decimal_places=2)
    payment_method: SupplierPaymentMethod
    notes: str | None = Field(default=None, max_length=2000)

    model_config = ConfigDict(extra="forbid")

    @field_validator("supplier_id", "payment_reference", mode="before")
    @classmethod
    def normalize_required_text(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("Value must not be blank")
        return value

    @field_validator("currency_code", mode="before")
    @classmethod
    def normalize_currency_code(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        value = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", value):
            raise ValueError("Currency code must be a three-letter ASCII code")
        return value

    @field_validator("notes", mode="before")
    @classmethod
    def normalize_notes(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value


class SupplierPaymentAllocationCreate(BaseModel):
    invoice_id: str = Field(min_length=1, max_length=128)
    amount: Decimal = Field(gt=Decimal("0.00"), max_digits=20, decimal_places=2)

    model_config = ConfigDict(extra="forbid")

    @field_validator("invoice_id", mode="before")
    @classmethod
    def normalize_invoice_id(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("Invoice id must not be blank")
        return value


class SupplierPaymentReverse(BaseModel):
    reason: str = Field(min_length=1, max_length=500)

    model_config = ConfigDict(extra="forbid")

    @field_validator("reason", mode="before")
    @classmethod
    def normalize_reason(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("Reversal reason must not be blank")
        return value


class SupplierPaymentResponse(BaseModel):
    id: str
    organization_id: str
    supplier_id: str
    supplier_code: str
    supplier_name: str
    supplier_identity_source: Literal["PAYMENT_SNAPSHOT", "CURRENT_SUPPLIER_MASTER"]
    payment_reference: str
    payment_date: date
    currency_code: str
    amount: Decimal
    payment_method: SupplierPaymentMethod
    notes: str | None
    created_by: str
    created_at: datetime | None
    status: str
    allocated_amount: Decimal
    unapplied_amount: Decimal
    allocation_count: int
    active_allocated_amount: Decimal
    active_allocation_count: int
    historical_allocated_amount: Decimal
    historical_allocation_count: int
    reversed_at: datetime | None
    reversal_id: str | None = None
    reversal_reason: str | None = None
    reversed_by: str | None = None

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentAllocationResponse(BaseModel):
    id: str
    organization_id: str
    payment_id: str
    invoice_id: str
    invoice_number: str
    invoice_date: date
    due_date: date
    currency_code: str
    invoice_status: Literal["DRAFT", "APPROVED", "CANCELLED"]
    supplier_id: str
    amount: Decimal
    idempotency_key: str
    created_by: str
    created_at: datetime | None

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentAllocationPage(BaseModel):
    items: list[SupplierPaymentAllocationResponse]
    next_cursor: str | None = None

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentAllocationCreatedResponse(BaseModel):
    """Response for allocation creation, preserving the original ORM-backed contract."""

    id: str
    organization_id: str
    payment_id: str
    invoice_id: str
    supplier_id: str
    amount: Decimal
    idempotency_key: str
    created_by: str
    created_at: datetime | None

    model_config = ConfigDict(from_attributes=True, extra="forbid")


class SupplierPaymentBankMatchCandidate(BaseModel):
    treasury_bank_account_id: str
    bank_name: str | None
    account_name: str
    bank_account_active: bool
    bank_transaction_id: str
    source_import_id: str
    source_format_version: str
    source_content_hash: str
    source_available: bool
    source_line_number: int | None = Field(ge=2)
    source_row_hash: str | None = Field(pattern=r"^[0-9a-f]{64}$")
    source_line_status: Literal["IMPORTED", "DUPLICATE"] | None
    source_line_available: bool
    transaction_date: date
    bank_amount: Decimal = Field(lt=Decimal("0"))
    payment_amount: Decimal = Field(gt=Decimal("0"))
    amount_difference: Decimal
    date_difference_days: int
    currency_code: str
    external_id: str
    reference: str | None
    reference_match: bool
    amount_match: bool
    date_match: bool
    currency_match: bool
    match_basis: Literal["REFERENCE_AMOUNT_DATE", "AMOUNT_DATE", "REFERENCE_ONLY"]
    blockers: list[str]
    reconciliation_event_id: str | None = None
    reconciliation_status: Literal[
        "AVAILABLE", "PROPOSAL_PENDING", "CONFIRMED", "REJECTED", "REVERSED"
    ] = "AVAILABLE"

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentReconciliationResponse(BaseModel):
    payment_id: str
    organization_id: str
    payment_reference: str
    payment_date: date
    currency_code: str
    payment_amount: Decimal = Field(gt=Decimal("0"))
    payment_method: SupplierPaymentMethod
    payment_reversed: bool
    reversal_id: str | None
    status: Literal[
        "NOT_APPLICABLE",
        "NO_CANDIDATE",
        "CANDIDATE_FOUND",
        "AMBIGUOUS",
        "REFERENCE_CONFLICT",
        "EVIDENCE_INCOMPLETE",
        "RECONCILIATION_PENDING",
        "ALREADY_RECONCILED",
    ]
    candidate_count: int = Field(ge=0)
    candidates_truncated: bool
    candidates: list[SupplierPaymentBankMatchCandidate]
    blockers: list[str]
    requires_human_confirmation: bool = True
    automatic_match_created: Literal[False] = False
    matching_policy: str = (
        "EXACT_NEGATIVE_BANK_AMOUNT_AND_OPERATION_DATE_IN_ACCOUNT_CURRENCY_OR_EXACT_PAYMENT_REFERENCE"
    )

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentWorklistItem(BaseModel):
    id: str
    organization_id: str
    supplier_id: str
    supplier_code: str
    supplier_name: str
    supplier_identity_source: Literal["PAYMENT_SNAPSHOT", "CURRENT_SUPPLIER_MASTER"]
    payment_reference: str
    payment_date: date
    currency_code: str
    amount: Decimal
    payment_method: SupplierPaymentMethod
    notes: str | None
    created_by: str
    created_at: datetime | None
    status: SupplierPaymentWorklistStatus
    allocated_amount: Decimal
    unapplied_amount: Decimal
    allocation_count: int
    active_allocated_amount: Decimal
    active_allocation_count: int
    historical_allocated_amount: Decimal
    historical_allocation_count: int
    reversed_at: datetime | None
    reversal_id: str | None = None
    reversal_reason: str | None = None
    reversed_by: str | None = None

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentWorklistResponse(BaseModel):
    items: list[SupplierPaymentWorklistItem]
    next_cursor: str | None = None

    model_config = ConfigDict(extra="forbid")



class SupplierPaymentBankReconciliationProposalCreate(BaseModel):
    bank_transaction_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=1, max_length=128)

    model_config = ConfigDict(extra="forbid")

    @field_validator("bank_transaction_id", "idempotency_key")
    @classmethod
    def trim_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Value must not be blank")
        return value


class SupplierPaymentBankReconciliationConfirmCreate(BaseModel):
    idempotency_key: str = Field(min_length=1, max_length=128)

    model_config = ConfigDict(extra="forbid")

    @field_validator("idempotency_key")
    @classmethod
    def trim_idempotency_key(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Idempotency-Key must not be blank")
        return value


class SupplierPaymentBankReconciliationReasonCreate(
    SupplierPaymentBankReconciliationConfirmCreate
):
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("reason")
    @classmethod
    def trim_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Reason must not be blank")
        return value


class SupplierPaymentBankReconciliationEventResponse(BaseModel):
    id: str
    organization_id: str
    bank_transaction_id: str
    supplier_payment_id: str
    event_sequence: int
    event_type: Literal["PROPOSED", "CONFIRMED", "REJECTED", "REVERSED"]
    previous_event_id: str | None
    actor_id: str
    idempotency_key: str
    occurred_at: datetime
    reason: str | None
    matching_basis: Literal["REFERENCE_AMOUNT_DATE", "AMOUNT_DATE"] | None
    evidence: dict | None

    model_config = ConfigDict(extra="forbid")
