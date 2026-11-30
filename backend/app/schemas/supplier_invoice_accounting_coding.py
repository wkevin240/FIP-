from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class SupplierInvoiceDebitAllocation(BaseModel):
    account_id: str = Field(min_length=1, max_length=255)
    amount: Decimal = Field(gt=Decimal("0.00"), max_digits=20, decimal_places=2)
    description: str | None = Field(default=None, max_length=255)

    @field_validator("account_id")
    @classmethod
    def normalize_account_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("account_id must not be blank")
        return normalized

    @field_validator("description")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class SupplierInvoiceAccountingCodingCreate(BaseModel):
    payable_account_id: str = Field(min_length=1, max_length=255)
    tax_component_account_id: str | None = Field(default=None, max_length=255)
    debit_allocations: list[SupplierInvoiceDebitAllocation] = Field(default_factory=list, max_length=100)

    @field_validator("payable_account_id", "tax_component_account_id")
    @classmethod
    def normalize_account_ids(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Account identifiers must not be blank")
        return normalized

    @model_validator(mode="after")
    def validate_allocation_accounts(self):
        account_ids = [line.account_id for line in self.debit_allocations]
        if len(account_ids) != len(set(account_ids)):
            raise ValueError("Each subtotal debit account may appear only once")
        if self.payable_account_id in account_ids:
            raise ValueError("Payable account cannot also be a subtotal debit account")
        if self.tax_component_account_id == self.payable_account_id:
            raise ValueError("Tax-component account cannot be the supplier payable account")
        return self


class SupplierInvoiceAccountingCodingDecision(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None


class SupplierInvoiceAccountingCodingLineResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    coding_id: str
    line_number: int
    account_id: str
    amount: Decimal
    description: str | None = None


class SupplierInvoiceAccountingCodingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: str
    invoice_id: str
    version: int
    currency_code_snapshot: str
    subtotal_snapshot: Decimal
    tax_amount_snapshot: Decimal
    total_amount_snapshot: Decimal
    payable_account_id: str
    tax_component_account_id: str | None = None
    status: str
    created_by: str
    created_at: datetime | None = None
    updated_at: datetime | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    decision_reason: str | None = None
    lines: list[SupplierInvoiceAccountingCodingLineResponse]
