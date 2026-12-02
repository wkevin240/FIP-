from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict


class BankTransactionResponse(BaseModel):
    id: str
    organization_id: str
    treasury_bank_account_id: str
    source_import_id: str
    transaction_date: date
    value_date: date | None
    amount: Decimal
    running_balance: Decimal | None = None
    description: str
    reference: str | None
    external_id: str
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BankStatementImportLineResponse(BaseModel):
    id: str
    organization_id: str
    statement_import_id: str
    line_number: int
    external_id: str
    bank_transaction_id: str
    row_hash: str
    status: str
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class BankStatementImportResponse(BaseModel):
    id: str
    organization_id: str
    treasury_bank_account_id: str
    imported_by_user_id: str
    idempotency_key: str
    content_hash: str
    source_filename: str
    source_available: bool
    source_size_bytes: int | None
    format_version: str
    opening_balance: Decimal | None = None
    closing_balance: Decimal | None = None
    row_count: int
    imported_count: int
    duplicate_count: int
    status: str
    created_at: datetime
    updated_at: datetime
    lines: list[BankStatementImportLineResponse]

    model_config = ConfigDict(from_attributes=True)



class BankStatementSourceIntegrityStatus(str, Enum):
    VERIFIED = "VERIFIED"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    INTEGRITY_MISMATCH = "INTEGRITY_MISMATCH"


class BankStatementSourceIntegrityResponse(BaseModel):
    import_id: str
    organization_id: str
    source_filename: str
    status: BankStatementSourceIntegrityStatus
    source_available: bool
    expected_content_hash: str
    actual_content_hash: str | None
    expected_source_size_bytes: int | None
    actual_source_size_bytes: int | None
    checked_at: datetime

    model_config = ConfigDict(extra="forbid")
