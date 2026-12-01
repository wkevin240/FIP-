import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import and_, desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.services.accounting.fiscal_period_mutation_guard import lock_open_fiscal_periods_for_dates
from app.audit.audit_context import AuditContext
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.supplier_payment_bank_reconciliation_ledger_link import (
    SupplierPaymentBankReconciliationLedgerLink,
)
from app.models.supplier_payment import (
    SupplierPayment,
    SupplierPaymentMethod,
    SupplierPaymentReversal,
)
from app.models.supplier_payment_bank_reconciliation_event import (
    SupplierPaymentBankReconciliationEvent,
)
from app.models.treasury.bank_statement_import import (
    BankStatementImport,
    BankStatementImportLine,
)
from app.models.treasury.bank_transaction import BankTransaction
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.schemas.supplier_payment import (
    SupplierPaymentBankReconciliationEventResponse,
)
from app.services.supplier_payment_bank_matching_service import (
    SupplierPaymentBankMatchingService,
)

CENT = Decimal("0.01")


class SupplierPaymentReconciliationService:
    """Persist append-only, maker-checker supplier-payment bank reconciliation events."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.preview_service = SupplierPaymentBankMatchingService(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _conflict(detail: str) -> HTTPException:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    @staticmethod
    def _serialize(event: SupplierPaymentBankReconciliationEvent) -> dict:
        return {
            "id": event.id,
            "organization_id": event.organization_id,
            "bank_transaction_id": event.bank_transaction_id,
            "supplier_payment_id": event.supplier_payment_id,
            "event_sequence": event.event_sequence,
            "event_type": event.event_type,
            "previous_event_id": event.previous_event_id,
            "actor_id": event.actor_id,
            "idempotency_key": event.idempotency_key,
            "occurred_at": event.occurred_at,
            "reason": event.reason,
            "matching_basis": event.matching_basis,
            "evidence": json.loads(event.evidence_json) if event.evidence_json else None,
        }

    @staticmethod
    def _validate_key(value: str) -> str:
        if not isinstance(value, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Idempotency-Key must be text",
            )
        key = value.strip()
        if not key or len(key) > 128:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Idempotency-Key must contain between 1 and 128 non-whitespace characters",
            )
        return key

    async def _transaction_for_update(
        self,
        organization_id: str,
        bank_transaction_id: str,
    ) -> BankTransaction:
        transaction = await self.session.scalar(
            select(BankTransaction)
            .where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.id == bank_transaction_id,
            )
            .with_for_update()
        )
        if transaction is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bank transaction not found",
            )
        return transaction

    async def _payment_for_update(
        self,
        organization_id: str,
        payment_id: str,
    ) -> SupplierPayment:
        payment = await self.session.scalar(
            select(SupplierPayment)
            .where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.id == payment_id,
            )
            .with_for_update()
        )
        if payment is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Supplier payment not found",
            )
        return payment

    async def _latest_for_update(
        self,
        organization_id: str,
        bank_transaction_id: str,
    ) -> SupplierPaymentBankReconciliationEvent | None:
        return await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent)
            .where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
            )
            .order_by(desc(SupplierPaymentBankReconciliationEvent.event_sequence))
            .limit(1)
            .with_for_update()
        )

    async def _active_event_for_payment(
        self,
        organization_id: str,
        payment_id: str,
        *,
        exclude_transaction_id: str | None = None,
    ) -> str | None:
        latest_by_transaction = (
            select(
                SupplierPaymentBankReconciliationEvent.bank_transaction_id.label("bank_transaction_id"),
                func.max(SupplierPaymentBankReconciliationEvent.event_sequence).label("event_sequence"),
            )
            .where(SupplierPaymentBankReconciliationEvent.organization_id == organization_id)
            .group_by(SupplierPaymentBankReconciliationEvent.bank_transaction_id)
            .subquery()
        )
        statement = (
            select(SupplierPaymentBankReconciliationEvent.id)
            .join(
                latest_by_transaction,
                and_(
                    latest_by_transaction.c.bank_transaction_id
                    == SupplierPaymentBankReconciliationEvent.bank_transaction_id,
                    latest_by_transaction.c.event_sequence
                    == SupplierPaymentBankReconciliationEvent.event_sequence,
                ),
            )
            .where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.supplier_payment_id == payment_id,
                SupplierPaymentBankReconciliationEvent.event_type.in_(("PROPOSED", "CONFIRMED")),
            )
            .limit(1)
        )
        if exclude_transaction_id is not None:
            statement = statement.where(
                SupplierPaymentBankReconciliationEvent.bank_transaction_id != exclude_transaction_id
            )
        return await self.session.scalar(statement)

    async def _verify_candidate(
        self,
        organization_id: str,
        payment: SupplierPayment,
        transaction: BankTransaction,
        *,
        allow_active_reconciliation_event_id: str | None = None,
    ):
        preview = await self.preview_service.preview(
            organization_id,
            payment.id,
            allow_active_reconciliation_event_id=allow_active_reconciliation_event_id,
        )
        if preview.status != "CANDIDATE_FOUND" or preview.candidate_count != 1 or len(preview.candidates) != 1:
            raise self._conflict(
                "Only one unambiguous, available and fully evidenced bank-debit candidate can be reconciled"
            )
        candidate = preview.candidates[0]
        if (
            candidate.bank_transaction_id != transaction.id
            or not candidate.amount_match
            or not candidate.date_match
            or not candidate.currency_match
            or candidate.match_basis not in {"REFERENCE_AMOUNT_DATE", "AMOUNT_DATE"}
            or not candidate.source_available
            or not candidate.source_line_available
        ):
            raise self._conflict(
                "Supplier payment and bank debit no longer satisfy the exact matching and source-evidence contract"
            )

        statement_import = await self.session.scalar(
            select(BankStatementImport)
            .options(undefer(BankStatementImport.source_content))
            .where(
                BankStatementImport.organization_id == organization_id,
                BankStatementImport.id == transaction.source_import_id,
                BankStatementImport.treasury_bank_account_id == transaction.treasury_bank_account_id,
            )
        )
        if (
            statement_import is None
            or statement_import.source_content is None
            or statement_import.source_size_bytes != len(statement_import.source_content)
            or hashlib.sha256(bytes(statement_import.source_content)).hexdigest()
            != statement_import.content_hash
        ):
            raise self._conflict(
                "The original bank statement bytes are unavailable or failed SHA-256 verification"
            )

        source_line = await self.session.scalar(
            select(BankStatementImportLine).where(
                BankStatementImportLine.organization_id == organization_id,
                BankStatementImportLine.statement_import_id == transaction.source_import_id,
                BankStatementImportLine.bank_transaction_id == transaction.id,
                BankStatementImportLine.external_id == transaction.external_id,
            )
        )
        if (
            source_line is None
            or source_line.status != "IMPORTED"
            or source_line.row_hash != transaction.row_hash
            or source_line.row_hash != candidate.source_row_hash
            or source_line.line_number != candidate.source_line_number
        ):
            raise self._conflict(
                "The imported source line no longer matches the bank transaction provenance"
            )
        return preview, candidate

    async def _persist(
        self,
        event: SupplierPaymentBankReconciliationEvent,
        *,
        action: str,
    ) -> dict:
        self.session.add(event)
        try:
            await self.session.flush()
            evidence_hash = (
                hashlib.sha256(event.evidence_json.encode("utf-8")).hexdigest()
                if event.evidence_json
                else None
            )
            await self.audit_repository.append(
                AuditContext(
                    organization_id=event.organization_id,
                    actor_id=event.actor_id,
                    action=action,
                    request_id=event.idempotency_key,
                ),
                entity_type="supplier_payment_bank_reconciliation_event",
                entity_id=event.id,
                payload={
                    "event_id": event.id,
                    "bank_transaction_id": event.bank_transaction_id,
                    "supplier_payment_id": event.supplier_payment_id,
                    "event_sequence": event.event_sequence,
                    "event_type": event.event_type,
                    "previous_event_id": event.previous_event_id,
                    "reason": event.reason,
                    "matching_basis": event.matching_basis,
                    "evidence_sha256": evidence_hash,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise self._conflict(
                "Supplier payment bank reconciliation conflicts with the current financial state"
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        await self.session.refresh(event)
        return self._serialize(event)

    async def propose(
        self,
        organization_id: str,
        actor_id: str,
        payment_id: str,
        bank_transaction_id: str,
        idempotency_key: str,
    ) -> dict:
        key = self._validate_key(idempotency_key)
        # Exact retries are read-only and remain available after close.
        transaction = await self.session.scalar(
            select(BankTransaction).where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.id == bank_transaction_id,
            )
        )
        if transaction is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bank transaction not found",
            )

        existing = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent).where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
                SupplierPaymentBankReconciliationEvent.actor_id == actor_id,
                SupplierPaymentBankReconciliationEvent.idempotency_key == key,
            )
        )
        if existing is not None:
            if existing.event_type == "PROPOSED" and existing.supplier_payment_id == payment_id:
                return self._serialize(existing)
            raise self._conflict(
                "Idempotency key was already used for a different supplier reconciliation event"
            )

        await lock_open_fiscal_periods_for_dates(
            self.session,
            organization_id,
            [transaction.transaction_date],
        )
        transaction = await self._transaction_for_update(organization_id, bank_transaction_id)

        existing = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent).where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
                SupplierPaymentBankReconciliationEvent.actor_id == actor_id,
                SupplierPaymentBankReconciliationEvent.idempotency_key == key,
            )
        )
        if existing is not None:
            if existing.event_type == "PROPOSED" and existing.supplier_payment_id == payment_id:
                return self._serialize(existing)
            raise self._conflict(
                "Idempotency key was already used for a different supplier reconciliation event"
            )

        payment = await self._payment_for_update(organization_id, payment_id)

        if payment.payment_method != SupplierPaymentMethod.BANK_TRANSFER.value:
            raise self._conflict("Only bank-transfer supplier payments can be reconciled to bank debits")
        if await self.session.scalar(
            select(SupplierPaymentReversal.id).where(
                SupplierPaymentReversal.organization_id == organization_id,
                SupplierPaymentReversal.payment_id == payment_id,
            )
        ):
            raise self._conflict("A reversed supplier payment cannot be reconciled")

        latest = await self._latest_for_update(organization_id, bank_transaction_id)
        if latest is not None and latest.event_type not in {"REJECTED", "REVERSED"}:
            raise self._conflict(
                "This bank debit already has an unresolved or confirmed supplier reconciliation"
            )

        active_payment_event = await self._active_event_for_payment(
            organization_id,
            payment_id,
            exclude_transaction_id=bank_transaction_id,
        )
        if active_payment_event is not None:
            raise self._conflict(
                "This supplier payment already has an active bank reconciliation"
            )

        preview, candidate = await self._verify_candidate(
            organization_id,
            payment,
            transaction,
        )
        evidence = {
            "payment": {
                "payment_id": payment.id,
                "supplier_id": payment.supplier_id,
                "supplier_code_snapshot": payment.supplier_code_snapshot,
                "supplier_name_snapshot": payment.supplier_name_snapshot,
                "payment_reference": payment.payment_reference,
                "payment_date": payment.payment_date.isoformat(),
                "amount": str(Decimal(payment.amount).quantize(CENT)),
                "currency_code": payment.currency_code,
            },
            "bank": {
                "bank_transaction_id": transaction.id,
                "treasury_bank_account_id": transaction.treasury_bank_account_id,
                "transaction_date": transaction.transaction_date.isoformat(),
                "amount": str(Decimal(transaction.amount).quantize(CENT)),
                "currency_code": candidate.currency_code,
                "external_id": transaction.external_id,
                "reference": transaction.reference,
                "source_import_id": candidate.source_import_id,
                "source_format_version": candidate.source_format_version,
                "source_content_hash": candidate.source_content_hash,
                "source_line_number": candidate.source_line_number,
                "source_row_hash": candidate.source_row_hash,
            },
            "matching_policy": preview.matching_policy,
            "match_basis": candidate.match_basis,
        }
        evidence_json = json.dumps(
            evidence,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        event = SupplierPaymentBankReconciliationEvent(
            id=str(uuid4()),
            organization_id=organization_id,
            bank_transaction_id=bank_transaction_id,
            supplier_payment_id=payment_id,
            event_sequence=(latest.event_sequence + 1) if latest is not None else 1,
            event_type="PROPOSED",
            previous_event_id=latest.id if latest is not None else None,
            actor_id=actor_id,
            idempotency_key=key,
            occurred_at=datetime.now(timezone.utc),
            reason=None,
            matching_basis=candidate.match_basis,
            evidence_json=evidence_json,
        )
        return await self._persist(event, action="SUPPLIER_PAYMENT_BANK_MATCH_PROPOSED")

    async def _decide(
        self,
        organization_id: str,
        actor_id: str,
        payment_id: str,
        bank_transaction_id: str,
        previous_event_id: str,
        idempotency_key: str,
        *,
        expected_previous_type: str,
        event_type: str,
        action: str,
        reason: str | None = None,
    ) -> dict:
        key = self._validate_key(idempotency_key)
        if event_type in {"REJECTED", "REVERSED"}:
            reason = reason.strip() if isinstance(reason, str) else ""
            if not reason:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="A nonblank reason is required for rejection or reversal",
                )
        transaction = await self.session.scalar(
            select(BankTransaction).where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.id == bank_transaction_id,
            )
        )
        if transaction is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bank transaction not found",
            )

        existing = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent).where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
                SupplierPaymentBankReconciliationEvent.actor_id == actor_id,
                SupplierPaymentBankReconciliationEvent.idempotency_key == key,
            )
        )
        if existing is not None:
            if (
                existing.event_type == event_type
                and existing.supplier_payment_id == payment_id
                and existing.previous_event_id == previous_event_id
                and existing.reason == reason
            ):
                return self._serialize(existing)
            raise self._conflict(
                "Idempotency key was already used for a different supplier reconciliation event"
            )

        await lock_open_fiscal_periods_for_dates(
            self.session,
            organization_id,
            [transaction.transaction_date],
        )
        transaction = await self._transaction_for_update(organization_id, bank_transaction_id)

        existing = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent).where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
                SupplierPaymentBankReconciliationEvent.actor_id == actor_id,
                SupplierPaymentBankReconciliationEvent.idempotency_key == key,
            )
        )
        if existing is not None:
            if (
                existing.event_type == event_type
                and existing.supplier_payment_id == payment_id
                and existing.previous_event_id == previous_event_id
                and existing.reason == reason
            ):
                return self._serialize(existing)
            raise self._conflict(
                "Idempotency key was already used for a different supplier reconciliation event"
            )

        payment = await self._payment_for_update(organization_id, payment_id)

        latest = await self._latest_for_update(organization_id, bank_transaction_id)
        if latest is None or latest.id != previous_event_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Supplier reconciliation event not found",
            )
        if (
            latest.event_type != expected_previous_type
            or latest.supplier_payment_id != payment_id
        ):
            raise self._conflict(
                "The supplier reconciliation event is no longer in a state that accepts this decision"
            )
        if latest.actor_id == actor_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="The previous supplier reconciliation actor cannot perform this decision",
            )

        if event_type == "CONFIRMED":
            if await self.session.scalar(
                select(SupplierPaymentReversal.id).where(
                    SupplierPaymentReversal.organization_id == organization_id,
                    SupplierPaymentReversal.payment_id == payment_id,
                )
            ):
                raise self._conflict("A reversed supplier payment cannot be confirmed")
            await self._verify_candidate(
                organization_id,
                payment,
                transaction,
                allow_active_reconciliation_event_id=previous_event_id,
            )

        if event_type == "REVERSED":
            latest_link = await self.session.scalar(
                select(SupplierPaymentBankReconciliationLedgerLink)
                .where(
                    SupplierPaymentBankReconciliationLedgerLink.organization_id == organization_id,
                    SupplierPaymentBankReconciliationLedgerLink.reconciliation_event_id == previous_event_id,
                )
                .order_by(desc(SupplierPaymentBankReconciliationLedgerLink.link_sequence))
                .limit(1)
                .with_for_update()
            )
            if latest_link is not None:
                linked_entry_status = await self.session.scalar(
                    select(JournalEntry.status)
                    .where(
                        JournalEntry.organization_id == organization_id,
                        JournalEntry.id == latest_link.journal_entry_id,
                    )
                    .with_for_update()
                )
                if linked_entry_status != JournalEntryStatus.REVERSED:
                    raise self._conflict(
                        "The linked supplier journal entry must be reversed before reversing the reconciliation"
                    )

        event = SupplierPaymentBankReconciliationEvent(
            id=str(uuid4()),
            organization_id=organization_id,
            bank_transaction_id=bank_transaction_id,
            supplier_payment_id=payment_id,
            event_sequence=latest.event_sequence + 1,
            event_type=event_type,
            previous_event_id=latest.id,
            actor_id=actor_id,
            idempotency_key=key,
            occurred_at=datetime.now(timezone.utc),
            reason=reason,
            matching_basis=None,
            evidence_json=None,
        )
        return await self._persist(event, action=action)

    async def confirm(
        self,
        organization_id: str,
        actor_id: str,
        payment_id: str,
        bank_transaction_id: str,
        proposal_id: str,
        idempotency_key: str,
    ) -> dict:
        return await self._decide(
            organization_id,
            actor_id,
            payment_id,
            bank_transaction_id,
            proposal_id,
            idempotency_key,
            expected_previous_type="PROPOSED",
            event_type="CONFIRMED",
            action="SUPPLIER_PAYMENT_BANK_MATCH_CONFIRMED",
        )

    async def reject(
        self,
        organization_id: str,
        actor_id: str,
        payment_id: str,
        bank_transaction_id: str,
        proposal_id: str,
        idempotency_key: str,
        reason: str,
    ) -> dict:
        return await self._decide(
            organization_id,
            actor_id,
            payment_id,
            bank_transaction_id,
            proposal_id,
            idempotency_key,
            expected_previous_type="PROPOSED",
            event_type="REJECTED",
            action="SUPPLIER_PAYMENT_BANK_MATCH_REJECTED",
            reason=reason,
        )

    async def reverse(
        self,
        organization_id: str,
        actor_id: str,
        payment_id: str,
        bank_transaction_id: str,
        confirmation_event_id: str,
        idempotency_key: str,
        reason: str,
    ) -> dict:
        return await self._decide(
            organization_id,
            actor_id,
            payment_id,
            bank_transaction_id,
            confirmation_event_id,
            idempotency_key,
            expected_previous_type="CONFIRMED",
            event_type="REVERSED",
            action="SUPPLIER_PAYMENT_BANK_MATCH_REVERSED",
            reason=reason,
        )

    async def history(
        self,
        organization_id: str,
        payment_id: str,
    ) -> list[dict]:
        payment = await self.session.scalar(
            select(SupplierPayment).where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.id == payment_id,
            )
        )
        if payment is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Supplier payment not found",
            )
        events = await self.session.scalars(
            select(SupplierPaymentBankReconciliationEvent)
            .where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.supplier_payment_id == payment_id,
            )
            .order_by(
                SupplierPaymentBankReconciliationEvent.occurred_at,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id,
                SupplierPaymentBankReconciliationEvent.event_sequence,
            )
        )
        return [self._serialize(event) for event in events.all()]
