from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4
import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.audit.audit_context import AuditContext
from app.domain.accounting.journal_entry.validators import JournalEntry as DomainJournalEntry
from app.domain.accounting.journal_entry.validators import JournalEntryValidationError, JournalLine
from app.core.enums.accounting import FiscalPeriodStatus
from app.models.accounting.account import Account
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.journal_entry import JournalEntry, JournalEntryLine, JournalEntryStatus
from app.models.accounting.journal_entry_reversal_event import JournalEntryReversalEvent
from app.models.accounting.ledger_posting import LedgerPosting
from app.repositories.accounting.journal_entry_repository import JournalEntryRepository
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.schemas.accounting.journal_entry import (
    JournalEntryCreate,
    JournalEntryReverse,
    JournalEntryReversalDecision,
)


class JournalEntryService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = JournalEntryRepository(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _request_hash(data: JournalEntryCreate | JournalEntryReverse) -> str:
        payload = data.model_dump(mode="json")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _audit_payload(entry: JournalEntry) -> dict:
        return {
            "journal_entry_id": entry.id,
            "fiscal_period_id": entry.fiscal_period_id,
            "entry_date": entry.entry_date.isoformat(),
            "status": entry.status.value,
            "idempotency_key": entry.idempotency_key,
            "lines": [
                {
                    "line_id": line.id,
                    "line_number": line.line_number,
                    "account_id": line.account_id,
                    "debit": str(line.debit),
                    "credit": str(line.credit),
                }
                for line in entry.lines
            ],
        }

    @staticmethod
    def _fiscal_period_lock(organization_id: str, period_id: str):
        return (
            select(FiscalPeriod)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == period_id,
            )
            .with_for_update()
        )

    @staticmethod
    def _journal_entry_lock(organization_id: str, entry_id: str):
        return (
            select(JournalEntry)
            .where(JournalEntry.organization_id == organization_id, JournalEntry.id == entry_id)
            .with_for_update()
        )

    async def _load_with_lines(self, organization_id: str, entry_id: str) -> JournalEntry:
        entry = await self.session.scalar(
            select(JournalEntry)
            .options(selectinload(JournalEntry.lines))
            .where(JournalEntry.organization_id == organization_id, JournalEntry.id == entry_id)
        )
        if entry is None:
            raise HTTPException(status_code=404, detail="Journal entry not found")
        return entry

    async def create(
        self,
        organization_id: str,
        actor_id: str,
        data: JournalEntryCreate,
        *,
        commit: bool = True,
    ) -> JournalEntry:
        request_hash = self._request_hash(data)
        existing = await self.repository.get_by_idempotency_key(organization_id, data.idempotency_key)
        if existing:
            if existing.idempotency_hash != request_hash:
                raise HTTPException(status_code=409, detail="Idempotency key was already used for a different journal entry")
            return await self._load_with_lines(organization_id, existing.id)

        period = await self.session.scalar(self._fiscal_period_lock(organization_id, data.fiscal_period_id))
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")
        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(status_code=409, detail="Journal entries can only be created in an open fiscal period")
        if not (period.start_date <= data.entry_date <= period.end_date):
            raise HTTPException(status_code=422, detail="Entry date must fall within the fiscal period")

        account_ids = [line.account_id for line in data.lines]
        accounts = list(
            await self.session.scalars(
                select(Account).where(
                    Account.organization_id == organization_id,
                    Account.id.in_(account_ids),
                )
            )
        )
        accounts_by_id = {account.id: account for account in accounts}
        missing = [account_id for account_id in account_ids if account_id not in accounts_by_id]
        if missing:
            raise HTTPException(status_code=404, detail=f"Account not found: {missing[0]}")
        inactive = next((account.id for account in accounts if not account.is_active), None)
        if inactive:
            raise HTTPException(status_code=409, detail=f"Account is inactive: {inactive}")

        try:
            DomainJournalEntry.from_lines(
                [JournalLine(account_id=line.account_id, debit=line.debit, credit=line.credit) for line in data.lines]
            )
        except JournalEntryValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        entry = JournalEntry(
            organization_id=organization_id,
            fiscal_period_id=data.fiscal_period_id,
            entry_date=data.entry_date,
            reference=data.reference.strip() if data.reference else None,
            description=data.description.strip(),
            idempotency_key=data.idempotency_key,
            idempotency_hash=request_hash,
            created_by=actor_id,
            status=JournalEntryStatus.DRAFT,
        )
        entry.lines = [
            JournalEntryLine(
                line_number=index,
                account_id=line.account_id,
                description=line.description.strip() if line.description else None,
                debit=line.debit,
                credit=line.credit,
            )
            for index, line in enumerate(data.lines, start=1)
        ]
        self.session.add(entry)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(organization_id=organization_id, actor_id=actor_id, action="JOURNAL_ENTRY_CREATED"),
                entity_type="journal_entry",
                entity_id=entry.id,
                payload=self._audit_payload(entry),
            )
            if commit:
                await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            if commit:
                existing = await self.repository.get_by_idempotency_key(organization_id, data.idempotency_key)
                if existing and existing.idempotency_hash == request_hash:
                    return await self._load_with_lines(organization_id, existing.id)
            raise HTTPException(status_code=409, detail="Journal entry conflicts with an existing idempotency key") from exc
        except Exception:
            await self.session.rollback()
            raise
        return await self._load_with_lines(organization_id, entry.id)

    async def get(self, organization_id: str, entry_id: str) -> JournalEntry:
        return await self._load_with_lines(organization_id, entry_id)

    async def _post_locked(
        self,
        entry: JournalEntry,
        organization_id: str,
        actor_id: str,
        *,
        allow_creator_posting: bool = False,
    ) -> JournalEntry:
        """Post a locked draft without committing; callers own the transaction."""
        if entry.status == JournalEntryStatus.POSTED:
            ledger_exists = await self.session.scalar(
                select(LedgerPosting.id)
                .where(LedgerPosting.organization_id == organization_id, LedgerPosting.journal_entry_id == entry.id)
                .limit(1)
            )
            if ledger_exists is None:
                raise HTTPException(status_code=409, detail="Posted journal entry has no ledger postings")
            return entry
        if entry.status != JournalEntryStatus.DRAFT:
            raise HTTPException(status_code=409, detail="Only draft journal entries can be posted")
        if (
            not allow_creator_posting
            and entry.reversal_of_id is None
            and entry.created_by is not None
            and entry.created_by == actor_id
        ):
            raise HTTPException(status_code=403, detail="Journal entry creator cannot post the same journal entry")

        period = await self.session.scalar(self._fiscal_period_lock(organization_id, entry.fiscal_period_id))
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")
        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(status_code=409, detail="Journal entries cannot be posted to a closed or locked fiscal period")
        if not (period.start_date <= entry.entry_date <= period.end_date):
            raise HTTPException(status_code=422, detail="Entry date must fall within the fiscal period")

        try:
            DomainJournalEntry.from_lines(
                [
                    JournalLine(account_id=line.account_id, debit=Decimal(line.debit), credit=Decimal(line.credit))
                    for line in entry.lines
                ]
            )
        except JournalEntryValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        existing = await self.session.scalar(
            select(LedgerPosting.id)
            .where(LedgerPosting.organization_id == organization_id, LedgerPosting.journal_entry_id == entry.id)
            .limit(1)
        )
        if existing:
            raise HTTPException(status_code=409, detail="Journal entry already has ledger postings")

        for line in entry.lines:
            self.session.add(
                LedgerPosting(
                    organization_id=entry.organization_id,
                    fiscal_period_id=entry.fiscal_period_id,
                    journal_entry_id=entry.id,
                    journal_entry_line_id=line.id,
                    account_id=line.account_id,
                    posting_date=entry.entry_date,
                    line_number=line.line_number,
                    description=line.description,
                    debit=line.debit,
                    credit=line.credit,
                )
            )
        entry.status = JournalEntryStatus.POSTED
        entry.posted_at = datetime.now(timezone.utc).replace(tzinfo=None)
        entry.posted_by = actor_id
        await self.session.flush()
        return entry

    async def post(self, organization_id: str, entry_id: str, actor_id: str) -> JournalEntry:
        entry_period = await self.session.scalar(
            select(JournalEntry.fiscal_period_id)
            .where(JournalEntry.organization_id == organization_id, JournalEntry.id == entry_id)
        )
        if entry_period is None:
            raise HTTPException(status_code=404, detail="Journal entry not found")
        period = await self.session.scalar(self._fiscal_period_lock(organization_id, entry_period))
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")

        entry = await self.session.scalar(
            select(JournalEntry)
            .options(selectinload(JournalEntry.lines))
            .where(JournalEntry.organization_id == organization_id, JournalEntry.id == entry_id)
            .with_for_update()
        )
        if entry is None:
            raise HTTPException(status_code=404, detail="Journal entry not found")
        try:
            was_already_posted = entry.status == JournalEntryStatus.POSTED
            await self._post_locked(entry, organization_id, actor_id)
            if not was_already_posted:
                await self.audit_repository.append(
                    AuditContext(organization_id=organization_id, actor_id=actor_id, action="JOURNAL_ENTRY_POSTED"),
                    entity_type="journal_entry",
                    entity_id=entry.id,
                    payload=self._audit_payload(entry),
                )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(status_code=409, detail="Journal entry could not be posted safely") from exc
        except Exception:
            await self.session.rollback()
            raise
        return await self._load_with_lines(organization_id, entry.id)

    async def _lock_reversal_context(self, organization_id: str, entry_id: str):
        original_period = await self.session.scalar(
            select(JournalEntry.fiscal_period_id).where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.id == entry_id,
            )
        )
        if original_period is None:
            raise HTTPException(status_code=404, detail="Journal entry not found")
        period = await self.session.scalar(
            self._fiscal_period_lock(organization_id, original_period)
        )
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")

        original = await self.session.scalar(
            select(JournalEntry)
            .options(selectinload(JournalEntry.lines))
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.id == entry_id,
            )
            .with_for_update()
        )
        if original is None:
            raise HTTPException(status_code=404, detail="Journal entry not found")

        events = list(
            await self.session.scalars(
                select(JournalEntryReversalEvent)
                .where(
                    JournalEntryReversalEvent.organization_id == organization_id,
                    JournalEntryReversalEvent.journal_entry_id == entry_id,
                )
                .order_by(JournalEntryReversalEvent.sequence_number.asc())
            )
        )
        return period, original, events

    async def request_reversal(
        self,
        organization_id: str,
        entry_id: str,
        actor_id: str,
        reason: str,
    ) -> JournalEntryReversalEvent:
        reason = reason.strip()
        if not reason:
            raise HTTPException(status_code=422, detail="Reversal request reason must not be blank")

        period, original, events = await self._lock_reversal_context(organization_id, entry_id)
        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(status_code=409, detail="A reversal request requires an open fiscal period")
        if original.status != JournalEntryStatus.POSTED:
            raise HTTPException(status_code=409, detail="Only a posted journal entry can be submitted for reversal")
        if original.created_by == actor_id:
            raise HTTPException(status_code=403, detail="Journal entry creator cannot request its own reversal")

        last_event = events[-1] if events else None
        if last_event is not None and last_event.event_type == "REVERSAL_REQUESTED":
            if last_event.actor_id == actor_id and last_event.reason == reason:
                return last_event
            raise HTTPException(status_code=409, detail="A journal reversal request is already pending")
        if last_event is not None and last_event.event_type == "REVERSAL_APPROVED":
            raise HTTPException(status_code=409, detail="The journal reversal request has already been approved")

        event = JournalEntryReversalEvent(
            id=str(uuid4()),
            organization_id=organization_id,
            journal_entry_id=entry_id,
            sequence_number=(last_event.sequence_number + 1) if last_event else 1,
            request_id=str(uuid4()),
            event_type="REVERSAL_REQUESTED",
            reason=reason,
            actor_id=actor_id,
        )
        self.session.add(event)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="JOURNAL_ENTRY_REVERSAL_REQUESTED",
                ),
                entity_type="journal_entry",
                entity_id=entry_id,
                payload={
                    "journal_entry_id": entry_id,
                    "event_id": event.id,
                    "request_id": event.request_id,
                    "sequence_number": event.sequence_number,
                    "reason": event.reason,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(status_code=409, detail="Journal reversal request conflicts with its current state") from exc
        except Exception:
            await self.session.rollback()
            raise
        return event

    async def decide_reversal(
        self,
        organization_id: str,
        entry_id: str,
        request_id: str,
        actor_id: str,
        data: JournalEntryReversalDecision,
    ) -> dict:
        period, original, events = await self._lock_reversal_context(organization_id, entry_id)
        last_event = events[-1] if events else None
        decision_type = "REVERSAL_APPROVED" if data.approve else "REVERSAL_REJECTED"
        if (
            data.approve
            and data.reversal is not None
            and data.reversal.request_id not in (None, request_id)
        ):
            raise HTTPException(status_code=409, detail="Reversal payload request_id does not match the decision path")

        # An exact decision retry is safe. An approval retry also verifies the
        # reversal payload against the already persisted idempotency hash.
        if (
            last_event is not None
            and last_event.request_id == request_id
            and last_event.event_type in {"REVERSAL_APPROVED", "REVERSAL_REJECTED"}
        ):
            if (
                last_event.event_type != decision_type
                or last_event.actor_id != actor_id
                or last_event.reason != data.reason
            ):
                raise HTTPException(status_code=409, detail="Journal reversal request already has a different decision")
            reversal = None
            if data.approve:
                if data.reversal is None:
                    raise HTTPException(status_code=422, detail="An approved reversal decision requires a reversal payload")
                reversal_data = data.reversal.model_copy(update={"request_id": request_id})
                reversal = await self.reverse(
                    organization_id,
                    entry_id,
                    actor_id,
                    reversal_data,
                    approved_request_id=request_id,
                    commit=False,
                )
            await self.session.commit()
            return {"event": last_event, "reversal": reversal}

        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(status_code=409, detail="A reversal decision requires an open fiscal period")
        if original.status != JournalEntryStatus.POSTED:
            raise HTTPException(status_code=409, detail="Only a posted journal entry can receive a reversal decision")
        if last_event is None or last_event.event_type != "REVERSAL_REQUESTED" or last_event.request_id != request_id:
            raise HTTPException(status_code=409, detail="There is no matching pending journal reversal request")
        if actor_id in {original.created_by, last_event.actor_id}:
            raise HTTPException(
                status_code=403,
                detail="Reversal decision maker must differ from the journal creator and requester",
            )

        if data.approve and self.session.get_bind().dialect.name == "postgresql":
            # Reversal approval and posting are one transaction. A caller may
            # already have set all constraints IMMEDIATE on this session; defer
            # only the two pair-level constraints until the final source/reversal
            # state and both ledger projections have been written. SQLite unit
            # tests do not install these PostgreSQL constraint triggers.
            await self.session.execute(
                text(
                    "SET CONSTRAINTS trg_journal_reversal_status_integrity, "
                    "trg_journal_reversal_approval_pair_integrity DEFERRED"
                )
            )

        event = JournalEntryReversalEvent(
            id=str(uuid4()),
            organization_id=organization_id,
            journal_entry_id=entry_id,
            sequence_number=last_event.sequence_number + 1,
            request_id=request_id,
            event_type=decision_type,
            reason=data.reason.strip(),
            actor_id=actor_id,
        )
        self.session.add(event)
        reversal = None
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action=(
                        "JOURNAL_ENTRY_REVERSAL_APPROVED"
                        if data.approve
                        else "JOURNAL_ENTRY_REVERSAL_REJECTED"
                    ),
                ),
                entity_type="journal_entry",
                entity_id=entry_id,
                payload={
                    "journal_entry_id": entry_id,
                    "event_id": event.id,
                    "request_id": request_id,
                    "sequence_number": event.sequence_number,
                    "reason": event.reason,
                },
            )
            if data.approve:
                if data.reversal is None:
                    raise HTTPException(status_code=422, detail="An approved reversal decision requires a reversal payload")
                reversal_data = data.reversal.model_copy(update={"request_id": request_id})
                reversal = await self.reverse(
                    organization_id,
                    entry_id,
                    actor_id,
                    reversal_data,
                    approved_request_id=request_id,
                    commit=False,
                )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(status_code=409, detail="Journal reversal decision conflicts with its current state") from exc
        except Exception:
            await self.session.rollback()
            raise
        return {"event": event, "reversal": reversal}

    async def get_reversal_lifecycle(self, organization_id: str, entry_id: str) -> dict:
        original = await self._load_with_lines(organization_id, entry_id)
        events = list(
            await self.session.scalars(
                select(JournalEntryReversalEvent)
                .where(
                    JournalEntryReversalEvent.organization_id == organization_id,
                    JournalEntryReversalEvent.journal_entry_id == entry_id,
                )
                .order_by(JournalEntryReversalEvent.sequence_number.asc())
            )
        )
        reversal_id = await self.session.scalar(
            select(JournalEntry.id).where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.reversal_of_id == entry_id,
            )
        )
        last_event = events[-1] if events else None
        if original.status == JournalEntryStatus.REVERSED and reversal_id is not None:
            lifecycle_status = "COMPLETED"
        elif last_event is None:
            lifecycle_status = "NONE"
        elif last_event.event_type == "REVERSAL_REQUESTED":
            lifecycle_status = "PENDING"
        elif last_event.event_type == "REVERSAL_REJECTED":
            lifecycle_status = "REJECTED"
        else:
            lifecycle_status = "APPROVED"
        return {
            "journal_entry_id": entry_id,
            "journal_status": original.status,
            "lifecycle_status": lifecycle_status,
            "reversal_journal_entry_id": reversal_id,
            "events": events,
        }

    async def reverse(
        self,
        organization_id: str,
        entry_id: str,
        actor_id: str,
        data: JournalEntryReverse,
        *,
        approved_request_id: str | None = None,
        commit: bool = True,
    ) -> JournalEntry:
        request_id = approved_request_id or data.request_id
        period, original, events = await self._lock_reversal_context(organization_id, entry_id)
        last_event = events[-1] if events else None

        request_hash = self._request_hash(data)
        legacy_payload = data.model_dump(mode="json", exclude={"request_id"})
        legacy_canonical = json.dumps(legacy_payload, sort_keys=True, separators=(",", ":"))
        legacy_request_hash = hashlib.sha256(legacy_canonical.encode("utf-8")).hexdigest()
        existing = await self.repository.get_by_idempotency_key(organization_id, data.idempotency_key)
        if existing:
            if existing.reversal_of_id != original.id:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key is already bound to a different journal reversal",
                )
            allowed_hashes = {request_hash}
            # Read-only compatibility for reversals created before the
            # approval-event migration: an exact retry must not create a new
            # reversal or be made unsafe by the added request_id field.
            if data.request_id is None and approved_request_id is None:
                allowed_hashes.add(legacy_request_hash)
            if existing.idempotency_hash not in allowed_hashes:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key was already used for a different reversal request",
                )
            if existing.status != JournalEntryStatus.POSTED or original.status != JournalEntryStatus.REVERSED:
                raise HTTPException(
                    status_code=409,
                    detail="Existing reversal is not in a completed state",
                )
            if last_event is not None:
                if (
                    last_event.event_type != "REVERSAL_APPROVED"
                    or last_event.request_id != request_id
                    or last_event.actor_id != actor_id
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Existing reversal does not match the approved request and decision maker",
                    )
            elif data.request_id is not None or approved_request_id is not None:
                raise HTTPException(
                    status_code=409,
                    detail="Approved reversal event is missing for this reversal",
                )
            return await self._load_with_lines(organization_id, existing.id)

        if request_id is None:
            raise HTTPException(
                status_code=409,
                detail="A posted journal reversal requires an approved reversal request",
            )
        if (
            last_event is None
            or last_event.event_type != "REVERSAL_APPROVED"
            or last_event.request_id != request_id
            or last_event.actor_id != actor_id
        ):
            raise HTTPException(
                status_code=409,
                detail="Journal reversal requires the matching approved request and decision maker",
            )
        if data.request_id is not None and data.request_id != request_id:
            raise HTTPException(status_code=409, detail="Reversal payload request_id does not match the approved request")
        if original.created_by is not None and original.created_by == actor_id:
            raise HTTPException(status_code=403, detail="Journal entry creator cannot reverse the same journal entry")
        if original.status != JournalEntryStatus.POSTED:
            raise HTTPException(status_code=409, detail="Only a posted journal entry can be reversed")
        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(status_code=409, detail="A reversal requires an open fiscal period")

        already_reversed = await self.session.scalar(
            select(JournalEntry.id).where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.reversal_of_id == original.id,
            )
        )
        if already_reversed:
            raise HTTPException(status_code=409, detail="Journal entry has already been reversed")

        reversal_date = data.entry_date or original.entry_date
        if not (period.start_date <= reversal_date <= period.end_date):
            raise HTTPException(status_code=422, detail="Reversal date must fall within the original fiscal period")

        reversal = JournalEntry(
            organization_id=organization_id,
            fiscal_period_id=original.fiscal_period_id,
            entry_date=reversal_date,
            reference=data.reference or original.reference,
            description=data.description or f"Reversal of journal entry {original.id}",
            status=JournalEntryStatus.DRAFT,
            idempotency_key=data.idempotency_key,
            idempotency_hash=request_hash,
            created_by=actor_id,
            reversal_of_id=original.id,
        )
        reversal.lines = [
            JournalEntryLine(
                line_number=index,
                account_id=line.account_id,
                description=line.description,
                debit=line.credit,
                credit=line.debit,
            )
            for index, line in enumerate(original.lines, start=1)
        ]
        self.session.add(reversal)
        try:
            await self.session.flush()
            await self._post_locked(reversal, organization_id, actor_id, allow_creator_posting=True)
            original.status = JournalEntryStatus.REVERSED
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="JOURNAL_ENTRY_REVERSED",
                ),
                entity_type="journal_entry",
                entity_id=reversal.id,
                payload={
                    "original_journal_entry_id": original.id,
                    "reversal_request_id": request_id,
                    "reversal": self._audit_payload(reversal),
                },
            )
            if commit:
                await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(
                status_code=409,
                detail="Journal entry reversal conflicts with an existing reversal or idempotency key",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        return await self._load_with_lines(organization_id, reversal.id)
