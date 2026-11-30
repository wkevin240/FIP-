import re

from pydantic import BaseModel, Field, field_validator


class FunctionalCurrencyConfigure(BaseModel):
    currency_code: str = Field(min_length=3, max_length=3)

    @field_validator("currency_code", mode="before")
    @classmethod
    def normalize_currency_code(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        normalized = value.strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", normalized):
            raise ValueError("Currency code must contain exactly three ASCII letters")
        return normalized


class FunctionalCurrencyResponse(BaseModel):
    organization_id: str
    functional_currency_code: str | None
    configured: bool
