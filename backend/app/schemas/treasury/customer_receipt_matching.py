from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel


class CustomerReceiptBankMatchCandidate(BaseModel):
    receipt_id: str
    receipt_number: str
    customer_id: str
    receipt_date: date
    amount: Decimal
    currency_code: str
    amount_difference: Decimal
    date_difference_days: int
    reference_match: bool
    amount_match: bool
    date_match: bool
    currency_match: bool
    match_basis: Literal["REFERENCE_AMOUNT_DATE", "AMOUNT_DATE", "REFERENCE_ONLY"]


class CustomerReceiptBankMatchPreview(BaseModel):
    organization_id: str
    treasury_bank_account_id: str
    bank_transaction_id: str
    source_import_id: str
    source_format_version: str
    source_content_hash: str
    source_available: bool
    source_sha256_verified: bool
    source_line_number: int | None
    source_row_hash: str | None
    source_line_status: Literal["IMPORTED", "DUPLICATE"] | None
    source_line_available: bool
    transaction_date: date
    bank_amount: Decimal
    currency_code: str
    external_id: str
    reference: str | None
    status: Literal[
        "NOT_APPLICABLE",
        "NO_CANDIDATE",
        "CANDIDATE_FOUND",
        "EVIDENCE_INCOMPLETE",
        "AMBIGUOUS",
        "REFERENCE_CONFLICT",
    ]
    candidate_count: int
    candidates_truncated: bool
    competing_bank_transaction_count: int
    candidates: list[CustomerReceiptBankMatchCandidate]
    blockers: list[str]
    requires_human_confirmation: bool = True
    automatic_match_created: bool = False
    matching_policy: str = (
        "EXACT_AMOUNT_AND_OPERATION_DATE_IN_ACCOUNT_CURRENCY_OR_EXACT_RECEIPT_NUMBER_REFERENCE"
    )
