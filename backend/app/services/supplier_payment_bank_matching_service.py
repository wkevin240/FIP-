from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import and_, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.supplier_payment import (
    SupplierPayment,
    SupplierPaymentMethod,
    SupplierPaymentReversal,
)
from app.models.supplier_payment_bank_reconciliation_event import (
    SupplierPaymentBankReconciliationEvent,
)
from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_statement_import import (
    BankStatementImport,
    BankStatementImportLine,
)
from app.models.treasury.bank_transaction import BankTransaction
from app.schemas.supplier_payment import (
    SupplierPaymentBankMatchCandidate,
    SupplierPaymentReconciliationResponse,
)

CENT = Decimal("0.01")


class SupplierPaymentBankMatchingService:
    """Read-only preview of tenant-scoped supplier payments against imported bank debits."""

    MAX_CANDIDATES = 100
    MATCHING_POLICY = (
        "EXACT_NEGATIVE_BANK_AMOUNT_AND_OPERATION_DATE_IN_ACCOUNT_CURRENCY_OR_EXACT_PAYMENT_REFERENCE"
    )

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def preview(
        self,
        organization_id: str,
        payment_id: str,
        *,
        limit: int = 20,
        allow_active_reconciliation_event_id: str | None = None,
    ) -> SupplierPaymentReconciliationResponse:
        if not 1 <= limit <= self.MAX_CANDIDATES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"limit must be between 1 and {self.MAX_CANDIDATES}",
            )

        payment_row = (
            await self.session.execute(
                select(SupplierPayment, SupplierPaymentReversal.id)
                .outerjoin(
                    SupplierPaymentReversal,
                    and_(
                        SupplierPaymentReversal.organization_id == SupplierPayment.organization_id,
                        SupplierPaymentReversal.payment_id == SupplierPayment.id,
                    ),
                )
                .where(
                    SupplierPayment.organization_id == organization_id,
                    SupplierPayment.id == payment_id,
                )
            )
        ).one_or_none()
        if payment_row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Supplier payment not found",
            )

        payment, reversal_id = payment_row
        payment_amount = Decimal(payment.amount).quantize(CENT)
        common = {
            "payment_id": payment.id,
            "organization_id": organization_id,
            "payment_reference": payment.payment_reference,
            "payment_date": payment.payment_date,
            "currency_code": payment.currency_code,
            "payment_amount": payment_amount,
            "payment_method": payment.payment_method,
            "payment_reversed": reversal_id is not None,
            "reversal_id": reversal_id,
            "candidate_count": 0,
            "candidates_truncated": False,
            "candidates": [],
            "matching_policy": self.MATCHING_POLICY,
        }

        if reversal_id is not None or payment.payment_method != SupplierPaymentMethod.BANK_TRANSFER.value:
            blockers = []
            if reversal_id is not None:
                blockers.append("PAYMENT_ALREADY_REVERSED")
            if payment.payment_method != SupplierPaymentMethod.BANK_TRANSFER.value:
                blockers.append("PAYMENT_METHOD_NOT_BANK_TRANSFER")
            return SupplierPaymentReconciliationResponse(
                **common,
                status="NOT_APPLICABLE",
                blockers=blockers,
            )

        latest_event_id = (
            select(SupplierPaymentBankReconciliationEvent.id)
            .where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == BankTransaction.id,
            )
            .order_by(desc(SupplierPaymentBankReconciliationEvent.event_sequence))
            .limit(1)
            .correlate(BankTransaction)
            .scalar_subquery()
        )
        candidate_total = func.count().over().label("candidate_total")
        statement = (
            select(
                BankTransaction,
                TreasuryBankAccount,
                BankStatementImport.id.label("source_import_id"),
                BankStatementImport.format_version.label("source_format_version"),
                BankStatementImport.content_hash.label("source_content_hash"),
                BankStatementImport.source_size_bytes.label("source_size_bytes"),
                BankStatementImportLine.line_number.label("source_line_number"),
                BankStatementImportLine.row_hash.label("source_row_hash"),
                BankStatementImportLine.status.label("source_line_status"),
                SupplierPaymentBankReconciliationEvent.id.label("reconciliation_event_id"),
                SupplierPaymentBankReconciliationEvent.event_type.label("reconciliation_event_type"),
                candidate_total,
            )
            .join(
                TreasuryBankAccount,
                and_(
                    TreasuryBankAccount.organization_id == BankTransaction.organization_id,
                    TreasuryBankAccount.id == BankTransaction.treasury_bank_account_id,
                ),
            )
            .join(
                BankStatementImport,
                and_(
                    BankStatementImport.organization_id == BankTransaction.organization_id,
                    BankStatementImport.id == BankTransaction.source_import_id,
                ),
            )
            .outerjoin(
                BankStatementImportLine,
                and_(
                    BankStatementImportLine.organization_id == BankTransaction.organization_id,
                    BankStatementImportLine.statement_import_id == BankTransaction.source_import_id,
                    BankStatementImportLine.bank_transaction_id == BankTransaction.id,
                    BankStatementImportLine.external_id == BankTransaction.external_id,
                ),
            )
            .outerjoin(
                SupplierPaymentBankReconciliationEvent,
                SupplierPaymentBankReconciliationEvent.id == latest_event_id,
            )
            .where(
                BankTransaction.organization_id == organization_id,
                TreasuryBankAccount.currency_code == payment.currency_code,
                BankTransaction.amount < 0,
                or_(
                    and_(
                        BankTransaction.amount == -payment_amount,
                        BankTransaction.transaction_date == payment.payment_date,
                    ),
                    BankTransaction.reference == payment.payment_reference,
                    BankTransaction.external_id == payment.payment_reference,
                ),
            )
            .order_by(
                BankTransaction.transaction_date.desc(),
                BankTransaction.treasury_bank_account_id,
                BankTransaction.id,
            )
            .limit(limit + 1)
        )
        rows = (await self.session.execute(statement)).all()
        total = int(rows[0].candidate_total) if rows else 0
        truncated = total > limit
        candidates = []

        for row in rows[:limit]:
            (
                transaction,
                bank_account,
                source_import_id,
                source_format_version,
                source_content_hash,
                source_size_bytes,
                source_line_number,
                source_row_hash,
                source_line_status,
                reconciliation_event_id,
                reconciliation_event_type,
                _,
            ) = row
            bank_amount = Decimal(transaction.amount).quantize(CENT)
            absolute_bank_amount = abs(bank_amount)
            amount_match = absolute_bank_amount == payment_amount
            date_match = transaction.transaction_date == payment.payment_date
            currency_match = bank_account.currency_code == payment.currency_code
            reference_match = (
                transaction.reference == payment.payment_reference
                or transaction.external_id == payment.payment_reference
            )
            blockers = []
            source_available = source_size_bytes is not None
            source_line_available = (
                source_line_number is not None
                and source_row_hash is not None
                and source_line_status == "IMPORTED"
                and source_row_hash == transaction.row_hash
            )
            if not source_available:
                blockers.append("ORIGINAL_BANK_STATEMENT_SOURCE_UNAVAILABLE")
            if not source_line_available:
                blockers.append("ORIGINAL_BANK_STATEMENT_LINE_UNAVAILABLE")

            reconciliation_status = {
                "PROPOSED": "PROPOSAL_PENDING",
                "CONFIRMED": "CONFIRMED",
                "REJECTED": "REJECTED",
                "REVERSED": "REVERSED",
            }.get(reconciliation_event_type, "AVAILABLE")
            active_reconciliation = (
                reconciliation_event_type in {"PROPOSED", "CONFIRMED"}
                and reconciliation_event_id != allow_active_reconciliation_event_id
            )
            if active_reconciliation:
                blockers.append("BANK_MOVEMENT_ALREADY_RECONCILED")

            if reference_match and amount_match and date_match and currency_match:
                match_basis = "REFERENCE_AMOUNT_DATE"
            elif amount_match and date_match and currency_match:
                match_basis = "AMOUNT_DATE"
            else:
                match_basis = "REFERENCE_ONLY"

            candidates.append(
                SupplierPaymentBankMatchCandidate(
                    treasury_bank_account_id=bank_account.id,
                    bank_name=bank_account.bank_name,
                    account_name=bank_account.account_name,
                    bank_account_active=bank_account.is_active,
                    bank_transaction_id=transaction.id,
                    source_import_id=source_import_id,
                    source_format_version=source_format_version,
                    source_content_hash=source_content_hash,
                    source_available=source_available,
                    source_line_number=source_line_number,
                    source_row_hash=source_row_hash,
                    source_line_status=source_line_status,
                    source_line_available=source_line_available,
                    reconciliation_event_id=reconciliation_event_id,
                    reconciliation_status=reconciliation_status,
                    transaction_date=transaction.transaction_date,
                    bank_amount=bank_amount,
                    payment_amount=payment_amount,
                    amount_difference=(absolute_bank_amount - payment_amount).quantize(CENT),
                    date_difference_days=(transaction.transaction_date - payment.payment_date).days,
                    currency_code=bank_account.currency_code,
                    external_id=transaction.external_id,
                    reference=transaction.reference,
                    reference_match=reference_match,
                    amount_match=amount_match,
                    date_match=date_match,
                    currency_match=currency_match,
                    match_basis=match_basis,
                    blockers=blockers,
                )
            )

        blockers: list[str] = []
        if total == 0:
            result_status = "NO_CANDIDATE"
            blockers.append("NO_ELIGIBLE_BANK_DEBIT_CANDIDATE")
        elif total > 1:
            result_status = "AMBIGUOUS"
            blockers.append("MULTIPLE_BANK_DEBIT_CANDIDATES")
            if truncated:
                blockers.append("BANK_DEBIT_CANDIDATES_TRUNCATED")
        else:
            candidate = candidates[0]
            if not candidate.amount_match:
                blockers.append("BANK_DEBIT_AMOUNT_MISMATCH")
            if not candidate.date_match:
                blockers.append("BANK_DEBIT_DATE_MISMATCH")
            if not candidate.currency_match:
                blockers.append("BANK_DEBIT_CURRENCY_MISMATCH")
            if blockers:
                result_status = "REFERENCE_CONFLICT"
            elif candidate.blockers and "BANK_MOVEMENT_ALREADY_RECONCILED" in candidate.blockers:
                blockers.extend(candidate.blockers)
                result_status = (
                    "RECONCILIATION_PENDING"
                    if candidate.reconciliation_status == "PROPOSAL_PENDING"
                    else "ALREADY_RECONCILED"
                )
            elif not candidate.source_available or not candidate.source_line_available:
                result_status = "EVIDENCE_INCOMPLETE"
                blockers.extend(candidate.blockers)
            else:
                result_status = "CANDIDATE_FOUND"

        return SupplierPaymentReconciliationResponse(
            **{
                **common,
                "candidate_count": total,
                "candidates_truncated": truncated,
                "candidates": candidates,
                "blockers": blockers,
                "requires_human_confirmation": result_status != "ALREADY_RECONCILED",
            },
            status=result_status,
        )
