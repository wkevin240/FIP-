from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class TreasuryBankAccountCreate(BaseModel):
    ledger_account_id: str = Field(min_length=1)
    bank_name: str | None = Field(default=None, max_length=128)
    account_name: str = Field(min_length=1, max_length=255)
    currency_code: str = Field(min_length=3, max_length=3)

    model_config = ConfigDict(extra="forbid")

    @field_validator("ledger_account_id", "account_name")
    @classmethod
    def trim_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be blank")
        return value

    @field_validator("bank_name")
    @classmethod
    def trim_optional_bank_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("currency_code")
    @classmethod
    def normalize_currency(cls, value: str) -> str:
        value = value.strip().upper()
        if len(value) != 3 or not value.isascii() or not value.isalpha():
            raise ValueError("currency_code must contain exactly three ASCII letters")
        return value


class TreasuryBankAccountResponse(BaseModel):
    id: str
    organization_id: str
    ledger_account_id: str
    bank_name: str | None
    account_name: str
    currency_code: str
    is_active: bool
    created_by: str
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
