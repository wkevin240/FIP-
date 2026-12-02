import hashlib
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.treasury.customer_receipt_matching_repository import (
    CustomerReceiptBankMatchingRepository,
)
from app.schemas.treasury.customer_receipt_matching import (
    CustomerReceiptBankMatchCandidate,
    CustomerReceiptBankMatchPreview,
)


class CustomerReceiptBankMatchingService:
    """Conservative, read-only candidate preview; never confirms or persists a match."""

    MAX_CANDIDATES = 100

    def __init__(self, session: AsyncSession) -> None:
        self.repository = CustomerReceiptBankMatchingRepository(session)

    async def preview(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        *,
        limit: int = 20,
    ) -> CustomerReceiptBankMatchPreview:
        if not 1 <= limit <= self.MAX_CANDIDATES:
            raise ValueError(f"limit must be between 1 and {self.MAX_CANDIDATES}")

        bank_account = await self.repository.get_bank_account(
            organization_id,
            treasury_bank_account_id,
        )
        if bank_account is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Treasury bank account not found",
            )

        transaction = await self.repository.get_bank_transaction(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        if transaction is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bank transaction not found",
            )

        source_import = await self.repository.get_source_import(
            organization_id,
            transaction.source_import_id,
        )
        if source_import is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Bank transaction source import is unavailable",
            )

        source_content = (
            bytes(source_import.source_content)
            if source_import.source_content is not None
            else None
        )
        source_size_matches = (
            source_content is not None
            and source_import.source_size_bytes == len(source_content)
        )
        source_available = bool(source_size_matches)
        source_sha256_verified = bool(
            source_available
            and hashlib.sha256(source_content).hexdigest() == source_import.content_hash
        )

        source_line = await self.repository.get_source_line(
            organization_id,
            source_import.id,
            transaction.id,
            transaction.external_id,
        )
        raw_line_status = getattr(source_line, "status", None)
        source_line_status = (
            raw_line_status.value
            if hasattr(raw_line_status, "value")
            else raw_line_status
        )
        source_line_number = (
            int(source_line.line_number) if source_line is not None else None
        )
        source_row_hash = (
            str(source_line.row_hash) if source_line is not None else None
        )
        source_line_available = bool(
            source_line is not None
            and source_line_status == "IMPORTED"
            and source_line_number is not None
            and source_line_number >= 2
            and source_line.external_id == transaction.external_id
            and source_line.row_hash == transaction.row_hash
        )

        blockers: list[str] = []
        if source_content is None:
            blockers.append("ORIGINAL_BANK_STATEMENT_SOURCE_UNAVAILABLE")
        elif not source_size_matches:
            blockers.append("ORIGINAL_BANK_STATEMENT_SOURCE_SIZE_MISMATCH")
        if source_available and not source_sha256_verified:
            blockers.append("ORIGINAL_BANK_STATEMENT_SOURCE_HASH_MISMATCH")
        if not source_line_available:
            blockers.append("ORIGINAL_BANK_STATEMENT_SOURCE_LINE_UNAVAILABLE")

        bank_amount = Decimal(transaction.amount)
        if bank_amount <= Decimal("0.00"):
            blockers.append("BANK_MOVEMENT_IS_OUTFLOW")
            return CustomerReceiptBankMatchPreview(
                organization_id=organization_id,
                treasury_bank_account_id=treasury_bank_account_id,
                bank_transaction_id=transaction.id,
                source_import_id=source_import.id,
                source_format_version=source_import.format_version,
                source_content_hash=source_import.content_hash,
                source_available=source_available,
                source_sha256_verified=source_sha256_verified,
                source_line_number=source_line_number,
                source_row_hash=source_row_hash,
                source_line_status=source_line_status,
                source_line_available=source_line_available,
                transaction_date=transaction.transaction_date,
                bank_amount=bank_amount,
                currency_code=bank_account.currency_code,
                external_id=transaction.external_id,
                reference=transaction.reference,
                status="NOT_APPLICABLE",
                candidate_count=0,
                candidates_truncated=False,
                competing_bank_transaction_count=0,
                candidates=[],
                blockers=blockers,
            )

        reference_values = {
            value.strip()
            for value in (transaction.reference, transaction.external_id)
            if isinstance(value, str) and value.strip()
        }
        rows = await self.repository.list_candidate_receipts(
            organization_id,
            currency_code=bank_account.currency_code,
            transaction_date=transaction.transaction_date,
            amount=bank_amount,
            reference_values=reference_values,
            limit=limit,
        )
        candidates_truncated = len(rows) > limit
        rows = rows[:limit]

        candidates: list[CustomerReceiptBankMatchCandidate] = []
        for receipt in rows:
            receipt_amount = Decimal(receipt.amount)
            amount_match = receipt_amount == bank_amount
            date_match = receipt.receipt_date == transaction.transaction_date
            currency_match = receipt.currency_code == bank_account.currency_code
            reference_match = receipt.receipt_number in reference_values

            if reference_match and amount_match and date_match and currency_match:
                match_basis = "REFERENCE_AMOUNT_DATE"
            elif amount_match and date_match and currency_match:
                match_basis = "AMOUNT_DATE"
            else:
                match_basis = "REFERENCE_ONLY"

            candidates.append(
                CustomerReceiptBankMatchCandidate(
                    receipt_id=receipt.id,
                    receipt_number=receipt.receipt_number,
                    customer_id=receipt.customer_id,
                    receipt_date=receipt.receipt_date,
                    amount=receipt_amount,
                    currency_code=receipt.currency_code,
                    amount_difference=receipt_amount - bank_amount,
                    date_difference_days=(
                        receipt.receipt_date - transaction.transaction_date
                    ).days,
                    reference_match=reference_match,
                    amount_match=amount_match,
                    date_match=date_match,
                    currency_match=currency_match,
                    match_basis=match_basis,
                )
            )

        competing_count = await self.repository.count_competing_bank_transactions(
            organization_id,
            treasury_bank_account_id,
            transaction_id=transaction.id,
            transaction_date=transaction.transaction_date,
            amount=bank_amount,
        )

        if not candidates:
            result_status = "NO_CANDIDATE"
            blockers.append("NO_CUSTOMER_RECEIPT_CANDIDATE")
        elif len(candidates) > 1 or candidates_truncated or competing_count > 0:
            result_status = "AMBIGUOUS"
            if len(candidates) > 1:
                blockers.append("MULTIPLE_CUSTOMER_RECEIPT_CANDIDATES")
            if candidates_truncated:
                blockers.append("CUSTOMER_RECEIPT_CANDIDATES_TRUNCATED")
            if competing_count > 0:
                blockers.append("COMPETING_BANK_MOVEMENTS")
        else:
            candidate = candidates[0]
            exact_amount_date_currency = (
                candidate.amount_match and candidate.date_match and candidate.currency_match
            )
            if candidate.reference_match and not exact_amount_date_currency:
                result_status = "REFERENCE_CONFLICT"
                if not candidate.currency_match:
                    blockers.append("RECEIPT_CURRENCY_MISMATCH")
                if not candidate.amount_match:
                    blockers.append("RECEIPT_AMOUNT_DIFFERENCE")
                if not candidate.date_match:
                    blockers.append("RECEIPT_DATE_DIFFERENCE")
            elif not (
                source_available and source_sha256_verified and source_line_available
            ):
                result_status = "EVIDENCE_INCOMPLETE"
            else:
                result_status = "CANDIDATE_FOUND"

        return CustomerReceiptBankMatchPreview(
            organization_id=organization_id,
            treasury_bank_account_id=treasury_bank_account_id,
            bank_transaction_id=transaction.id,
            source_import_id=source_import.id,
            source_format_version=source_import.format_version,
            source_content_hash=source_import.content_hash,
            source_available=source_available,
            source_sha256_verified=source_sha256_verified,
            source_line_number=source_line_number,
            source_row_hash=source_row_hash,
            source_line_status=source_line_status,
            source_line_available=source_line_available,
            transaction_date=transaction.transaction_date,
            bank_amount=bank_amount,
            currency_code=bank_account.currency_code,
            external_id=transaction.external_id,
            reference=transaction.reference,
            status=result_status,
            candidate_count=len(candidates),
            candidates_truncated=candidates_truncated,
            competing_bank_transaction_count=competing_count,
            candidates=candidates,
            blockers=blockers,
        )
