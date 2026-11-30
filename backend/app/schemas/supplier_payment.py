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
    supplier_id: str
    amount: Decimal
    idempotency_key: str
    created_by: str
    created_at: datetime | None

    model_config = ConfigDict(from_attributes=True, extra="forbid")


class SupplierPaymentReconciliationResponse(SupplierPaymentResponse):
    pass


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
    reversed_at: datetime | None
    reversal_id: str | None = None
    reversal_reason: str | None = None
    reversed_by: str | None = None

    model_config = ConfigDict(extra="forbid")


class SupplierPaymentWorklistResponse(BaseModel):
    items: list[SupplierPaymentWorklistItem]
    next_cursor: str | None = None

    model_config = ConfigDict(extra="forbid")
