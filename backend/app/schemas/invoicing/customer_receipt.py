from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

AllocationStatus = Literal["UNAPPLIED", "PARTIALLY_APPLIED", "FULLY_APPLIED"]


class CustomerReceiptCreate(BaseModel):
    customer_id: str = Field(min_length=1)
    receipt_number: str = Field(min_length=1, max_length=100)
    receipt_date: date
    currency_code: str
    amount: Decimal = Field(gt=0, max_digits=20, decimal_places=2)

    model_config = ConfigDict(extra="forbid")

    @field_validator("customer_id", "receipt_number")
    @classmethod
    def trim_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value

    @field_validator("currency_code")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        value = value.strip().upper()
        if len(value) != 3 or not value.isascii() or not value.isalpha():
            raise ValueError("currency_code must contain exactly three ASCII letters")
        return value


class CustomerReceiptAllocationCreate(BaseModel):
    invoice_id: str = Field(min_length=1)
    amount: Decimal = Field(gt=0, max_digits=20, decimal_places=2)
    idempotency_key: str = Field(min_length=1, max_length=255)

    model_config = ConfigDict(extra="forbid")

    @field_validator("invoice_id", "idempotency_key")
    @classmethod
    def trim_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value


class CustomerReceiptAllocationResponse(BaseModel):
    id: str
    organization_id: str
    receipt_id: str
    invoice_id: str
    customer_id: str
    amount: Decimal
    idempotency_key: str
    allocated_by: str
    allocated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CustomerReceiptAllocationReversalCreate(BaseModel):
    reason: str = Field(min_length=1, max_length=500)

    model_config = ConfigDict(extra="forbid")

    @field_validator("reason")
    @classmethod
    def trim_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("reason must not be blank")
        return value


class CustomerReceiptAllocationReversalResponse(BaseModel):
    id: str
    organization_id: str
    allocation_id: str
    receipt_id: str
    invoice_id: str
    customer_id: str
    amount: Decimal
    reason: str
    reversed_by: str
    reversed_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CustomerReceiptResponse(BaseModel):
    id: str
    organization_id: str
    customer_id: str
    receipt_number: str
    receipt_date: date
    currency_code: str
    amount: Decimal
    created_by: str
    created_at: datetime
    allocated_amount: Decimal
    unapplied_amount: Decimal
    allocation_status: AllocationStatus


class CustomerReceiptDetailResponse(CustomerReceiptResponse):
    allocations: list[CustomerReceiptAllocationResponse]
    reversals: list[CustomerReceiptAllocationReversalResponse] = Field(default_factory=list)
