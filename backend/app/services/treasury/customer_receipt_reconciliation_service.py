import hashlib
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.audit_context import AuditContext
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.treasury.bank_reconciliation_event import BankReconciliationEvent
from app.models.treasury.bank_reconciliation_ledger_link import (
    BankReconciliationLedgerLink,
)
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.repositories.treasury.bank_reconciliation_event_repository import (
    BankReconciliationEventRepository,
)
from app.services.treasury.customer_receipt_matching_service import (
    CustomerReceiptBankMatchingService,
)


class CustomerReceiptReconciliationService:
    """Persist human decisions without mutating bank or receipt source records."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = BankReconciliationEventRepository(session)
        self.preview_service = CustomerReceiptBankMatchingService(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _serialize(event: BankReconciliationEvent) -> dict:
        evidence = json.loads(event.evidence_json) if event.evidence_json else None
        return {
            "id": event.id,
            "organization_id": event.organization_id,
            "bank_transaction_id": event.bank_transaction_id,
            "receipt_id": event.receipt_id,
            "event_sequence": event.event_sequence,
            "event_type": event.event_type,
            "previous_event_id": event.previous_event_id,
            "actor_id": event.actor_id,
            "idempotency_key": event.idempotency_key,
            "occurred_at": event.occurred_at,
            "reason": event.reason,
            "matching_basis": event.matching_basis,
            "evidence": evidence,
        }

    @staticmethod
    def _conflict(detail: str) -> HTTPException:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    async def _persist(self, event: BankReconciliationEvent, *, action: str) -> dict:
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
                ),
                entity_type="bank_reconciliation_event",
                entity_id=event.id,
                payload={
                    "event_id": event.id,
                    "bank_transaction_id": event.bank_transaction_id,
                    "receipt_id": event.receipt_id,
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
                "The reconciliation event conflicts with the current financial state"
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        await self.session.refresh(event)
        return self._serialize(event)

    async def _existing_event(
        self,
        organization_id: str,
        transaction_id: str,
        actor_id: str,
        idempotency_key: str,
        *,
        expected_type: str,
        previous_event_id: str,
        receipt_id: str | None = None,
        reason: str | None = None,
    ) -> dict | None:
        existing = await self.repository.get_by_idempotency_key(
            organization_id,
            transaction_id,
            actor_id,
            idempotency_key,
        )
        if existing is None:
            return None
        if (
            existing.event_type != expected_type
            or existing.previous_event_id != previous_event_id
            or (receipt_id is not None and existing.receipt_id != receipt_id)
            or existing.reason != reason
        ):
            raise self._conflict("Idempotency key was already used for a different reconciliation event")
        return self._serialize(existing)

    async def propose(
        self,
        organization_id: str,
        actor_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        receipt_id: str,
        idempotency_key: str,
    ) -> dict:
        transaction = await self.repository.get_transaction_for_update(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")

        existing = await self.repository.get_by_idempotency_key(
            organization_id,
            transaction_id,
            actor_id,
            idempotency_key,
        )
        if existing is not None:
            if existing.event_type == "PROPOSED" and existing.receipt_id == receipt_id:
                return self._serialize(existing)
            raise self._conflict("Idempotency key was already used for a different reconciliation event")

        receipt = await self.repository.get_receipt(organization_id, receipt_id)
        if receipt is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer receipt not found")

        latest = await self.repository.get_latest_for_update(organization_id, transaction_id)
        if latest is not None and latest.event_type not in {"REJECTED", "REVERSED"}:
            raise self._conflict("This bank transaction already has an unresolved or confirmed reconciliation")

        preview = await self.preview_service.preview(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        candidates = [candidate for candidate in preview.candidates if candidate.receipt_id == receipt_id]
        if preview.status != "CANDIDATE_FOUND" or preview.candidate_count != 1 or len(candidates) != 1:
            raise self._conflict("Only one unambiguous exact customer receipt candidate can be proposed")

        candidate = candidates[0]
        if not (
            candidate.amount_match
            and candidate.date_match
            and candidate.currency_match
            and candidate.match_basis in {"REFERENCE_AMOUNT_DATE", "AMOUNT_DATE"}
        ):
            raise self._conflict("A reconciliation proposal requires exact amount, date and currency equality")

        evidence = {
            "bank": {
                "transaction_id": preview.bank_transaction_id,
                "source_import_id": preview.source_import_id,
                "source_format_version": preview.source_format_version,
                "source_content_hash": preview.source_content_hash,
                "source_available": preview.source_available,
                "transaction_date": preview.transaction_date.isoformat(),
                "amount": str(preview.bank_amount),
                "currency_code": preview.currency_code,
                "external_id": preview.external_id,
                "reference": preview.reference,
            },
            "receipt": {
                "receipt_id": candidate.receipt_id,
                "receipt_number": candidate.receipt_number,
                "customer_id": candidate.customer_id,
                "receipt_date": candidate.receipt_date.isoformat(),
                "amount": str(candidate.amount),
                "currency_code": candidate.currency_code,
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
        event = BankReconciliationEvent(
            id=str(uuid4()),
            organization_id=organization_id,
            bank_transaction_id=transaction_id,
            receipt_id=receipt_id,
            event_sequence=(latest.event_sequence + 1) if latest is not None else 1,
            event_type="PROPOSED",
            previous_event_id=latest.id if latest is not None else None,
            actor_id=actor_id,
            idempotency_key=idempotency_key,
            occurred_at=datetime.now(timezone.utc),
            reason=None,
            matching_basis=candidate.match_basis,
            evidence_json=evidence_json,
        )
        return await self._persist(event, action="BANK_RECEIPT_MATCH_PROPOSED")

    async def _decide(
        self,
        organization_id: str,
        actor_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        previous_event_id: str,
        idempotency_key: str,
        *,
        expected_previous_type: str,
        event_type: str,
        action: str,
        reason: str | None = None,
    ) -> dict:
        transaction = await self.repository.get_transaction_for_update(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")

        existing = await self._existing_event(
            organization_id,
            transaction_id,
            actor_id,
            idempotency_key,
            expected_type=event_type,
            previous_event_id=previous_event_id,
            reason=reason,
        )
        if existing is not None:
            return existing

        latest = await self.repository.get_latest_for_update(organization_id, transaction_id)
        if latest is None or latest.id != previous_event_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reconciliation event not found")
        if latest.event_type != expected_previous_type:
            raise self._conflict("The reconciliation event is no longer in a state that accepts this decision")

        # A confirmed reconciliation may already support an immutable ledger link.
        # Keep the bank movement as the serialization root shared with link creation,
        # then lock the latest link and its journal entry before allowing a reversal.
        if event_type == "REVERSED":
            latest_link = await self.session.scalar(
                select(BankReconciliationLedgerLink)
                .where(
                    BankReconciliationLedgerLink.organization_id == organization_id,
                    BankReconciliationLedgerLink.reconciliation_event_id == previous_event_id,
                )
                .order_by(desc(BankReconciliationLedgerLink.link_sequence))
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
                        "The linked journal entry must be reversed before reversing the reconciliation"
                    )

        event = BankReconciliationEvent(
            id=str(uuid4()),
            organization_id=organization_id,
            bank_transaction_id=transaction_id,
            receipt_id=latest.receipt_id,
            event_sequence=latest.event_sequence + 1,
            event_type=event_type,
            previous_event_id=latest.id,
            actor_id=actor_id,
            idempotency_key=idempotency_key,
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
        treasury_bank_account_id: str,
        transaction_id: str,
        proposal_id: str,
        idempotency_key: str,
    ) -> dict:
        return await self._decide(
            organization_id,
            actor_id,
            treasury_bank_account_id,
            transaction_id,
            proposal_id,
            idempotency_key,
            expected_previous_type="PROPOSED",
            event_type="CONFIRMED",
            action="BANK_RECEIPT_MATCH_CONFIRMED",
        )

    async def reject(
        self,
        organization_id: str,
        actor_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        proposal_id: str,
        idempotency_key: str,
        reason: str,
    ) -> dict:
        return await self._decide(
            organization_id,
            actor_id,
            treasury_bank_account_id,
            transaction_id,
            proposal_id,
            idempotency_key,
            expected_previous_type="PROPOSED",
            event_type="REJECTED",
            action="BANK_RECEIPT_MATCH_REJECTED",
            reason=reason,
        )

    async def reverse(
        self,
        organization_id: str,
        actor_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        confirmation_event_id: str,
        idempotency_key: str,
        reason: str,
    ) -> dict:
        return await self._decide(
            organization_id,
            actor_id,
            treasury_bank_account_id,
            transaction_id,
            confirmation_event_id,
            idempotency_key,
            expected_previous_type="CONFIRMED",
            event_type="REVERSED",
            action="BANK_RECEIPT_MATCH_REVERSED",
            reason=reason,
        )

    async def history(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
    ) -> list[dict]:
        transaction = await self.repository.get_transaction(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")
        events = await self.repository.list_for_transaction(organization_id, transaction_id)
        return [self._serialize(event) for event in events]
