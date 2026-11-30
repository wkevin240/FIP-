from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.audit.audit_context import AuditContext
from app.core.enums.accounting import FiscalPeriodStatus
from app.domain.accounting.journal_entry.validators import JournalEntry as DomainJournalEntry
from app.domain.accounting.journal_entry.validators import JournalEntryValidationError, JournalLine
from app.models.accounting.account import Account
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.journal_entry import JournalEntry, JournalEntryLine, JournalEntryStatus
from app.models.organization import Organization
from app.models.supplier_invoice import SupplierInvoice, SupplierInvoiceStatus
from app.models.supplier_invoice_accounting_coding import SupplierInvoiceAccountingCoding
from app.models.supplier_invoice_journal_draft import SupplierInvoiceJournalDraft
from app.models.supplier_invoice_journal_draft_void_event import SupplierInvoiceJournalDraftVoidEvent
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.schemas.accounting.journal_entry import JournalEntryCreate, JournalEntryLineCreate
from app.schemas.supplier_invoice_journal_draft import SupplierInvoiceJournalDraftCreate


class SupplierInvoiceJournalDraftService:
    """Create a balanced DRAFT journal from an approved, explicitly coded invoice."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _request_hash(
        invoice_id: str,
        data: SupplierInvoiceJournalDraftCreate,
    ) -> str:
        payload = {
            "invoice_id": invoice_id,
            "coding_id": data.coding_id,
            "fiscal_period_id": data.fiscal_period_id,
            "entry_date": data.entry_date.isoformat(),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _journal_request_hash(data: JournalEntryCreate) -> str:
        canonical = json.dumps(
            data.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _load_options():
        return selectinload(SupplierInvoiceJournalDraft.journal_entry).selectinload(JournalEntry.lines)

    @staticmethod
    def _journal_audit_payload(entry: JournalEntry) -> dict:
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

    async def create_draft(
        self,
        organization_id: str,
        actor_id: str,
        invoice_id: str,
        idempotency_key: str,
        data: SupplierInvoiceJournalDraftCreate,
    ) -> SupplierInvoiceJournalDraft:
        normalized_key = idempotency_key.strip()
        if not normalized_key:
            raise HTTPException(status_code=422, detail="Idempotency-Key must not be blank")
        if len(normalized_key) > 128:
            raise HTTPException(status_code=422, detail="Idempotency-Key cannot exceed 128 characters")

        request_hash = self._request_hash(invoice_id, data)
        existing_key = await self.session.scalar(
            select(SupplierInvoiceJournalDraft)
            .options(self._load_options())
            .where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.idempotency_key == normalized_key,
            )
        )
        if existing_key is not None:
            if existing_key.request_hash != request_hash or existing_key.invoice_id != invoice_id:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key was already used for a different supplier-invoice journal request",
                )
            return existing_key

        invoice = await self.session.scalar(
            select(SupplierInvoice)
            .where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.id == invoice_id,
            )
            .with_for_update()
        )
        if invoice is None:
            raise HTTPException(status_code=404, detail="Supplier invoice not found")

        # Recheck after taking the invoice lock. A concurrent request using the
        # same key may have committed while this transaction waited for that lock.
        existing_key = await self.session.scalar(
            select(SupplierInvoiceJournalDraft)
            .options(self._load_options())
            .where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.idempotency_key == normalized_key,
            )
        )
        if existing_key is not None:
            if existing_key.request_hash != request_hash or existing_key.invoice_id != invoice_id:
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key was already used for a different supplier-invoice journal request",
                )
            return existing_key

        if invoice.status != SupplierInvoiceStatus.APPROVED:
            raise HTTPException(status_code=409, detail="Journal draft requires an approved supplier invoice")

        coding = await self.session.scalar(
            select(SupplierInvoiceAccountingCoding)
            .options(selectinload(SupplierInvoiceAccountingCoding.lines))
            .where(
                SupplierInvoiceAccountingCoding.organization_id == organization_id,
                SupplierInvoiceAccountingCoding.invoice_id == invoice_id,
                SupplierInvoiceAccountingCoding.id == data.coding_id,
            )
            .with_for_update()
        )
        if coding is None:
            raise HTTPException(status_code=404, detail="Supplier invoice accounting coding not found")
        if coding.status != "APPROVED" or coding.decided_by is None:
            raise HTTPException(status_code=409, detail="Journal draft requires an approved accounting coding")

        if actor_id in {
            invoice.created_by,
            invoice.approved_by,
            coding.created_by,
            coding.decided_by,
        }:
            raise HTTPException(
                status_code=403,
                detail="Journal draft creator must differ from invoice and coding creators and reviewers",
            )

        organization = await self.session.scalar(
            select(Organization).where(Organization.id == organization_id)
        )
        if organization is None:
            raise HTTPException(status_code=404, detail="Organization not found")
        currency_code = organization.functional_currency_code
        if currency_code is None or currency_code != invoice.currency_code:
            raise HTTPException(
                status_code=409,
                detail="Invoice currency must equal the configured organization functional currency",
            )
        if (
            coding.currency_code_snapshot != currency_code
            or coding.currency_code_snapshot != invoice.currency_code
            or Decimal(coding.subtotal_snapshot) != Decimal(invoice.subtotal)
            or Decimal(coding.tax_amount_snapshot) != Decimal(invoice.tax_amount)
            or Decimal(coding.total_amount_snapshot) != Decimal(invoice.total_amount)
        ):
            raise HTTPException(status_code=409, detail="Approved accounting coding no longer matches its invoice")

        subtotal = Decimal(invoice.subtotal).quantize(Decimal("0.01"))
        tax_amount = Decimal(invoice.tax_amount).quantize(Decimal("0.01"))
        total_amount = Decimal(invoice.total_amount).quantize(Decimal("0.01"))
        if total_amount <= 0:
            raise HTTPException(status_code=422, detail="Only positive supplier invoices can create a journal draft")
        if tax_amount > 0 and not coding.tax_component_account_id:
            raise HTTPException(status_code=409, detail="Approved coding has no explicit tax-component account")
        if tax_amount == 0 and coding.tax_component_account_id is not None:
            raise HTTPException(status_code=409, detail="Approved coding contains an unexpected tax-component account")

        period = await self.session.scalar(
            select(FiscalPeriod)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == data.fiscal_period_id,
            )
            .with_for_update()
        )
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")
        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(status_code=409, detail="Journal draft requires an open fiscal period")
        if not (period.start_date <= data.entry_date <= period.end_date):
            raise HTTPException(status_code=422, detail="Journal entry date must fall within the selected fiscal period")

        coding_lines = sorted(coding.lines, key=lambda line: line.line_number)
        if any(line.account_id == coding.payable_account_id for line in coding_lines):
            raise HTTPException(
                status_code=409,
                detail="Approved subtotal allocations cannot use the supplier-payable account",
            )
        if tax_amount > 0 and coding.tax_component_account_id == coding.payable_account_id:
            raise HTTPException(
                status_code=409,
                detail="Tax-component and supplier-payable accounts must be different",
            )
        allocated_subtotal = sum((Decimal(line.amount) for line in coding_lines), Decimal("0.00"))
        if allocated_subtotal != subtotal:
            raise HTTPException(status_code=409, detail="Approved debit allocations no longer equal the invoice subtotal")
        if subtotal > 0 and not coding_lines:
            raise HTTPException(status_code=409, detail="Approved coding has no subtotal debit allocations")

        account_ids = {
            coding.payable_account_id,
            *[line.account_id for line in coding_lines],
            *([coding.tax_component_account_id] if coding.tax_component_account_id else []),
        }
        accounts = list(
            await self.session.scalars(
                select(Account)
                .where(
                    Account.organization_id == organization_id,
                    Account.id.in_(sorted(account_ids)),
                )
                .order_by(Account.id)
                .with_for_update(read=True)
            )
        )
        active_account_ids = {account.id for account in accounts if account.is_active}
        if active_account_ids != account_ids:
            raise HTTPException(
                status_code=409,
                detail="All approved coding accounts must remain active and belong to this organization",
            )

        latest_void_event_type = (
            select(SupplierInvoiceJournalDraftVoidEvent.event_type)
            .where(
                SupplierInvoiceJournalDraftVoidEvent.organization_id
                == SupplierInvoiceJournalDraft.organization_id,
                SupplierInvoiceJournalDraftVoidEvent.draft_id == SupplierInvoiceJournalDraft.id,
            )
            .order_by(SupplierInvoiceJournalDraftVoidEvent.sequence_number.desc())
            .limit(1)
            .scalar_subquery()
        )
        active_invoice_draft_id = await self.session.scalar(
            select(SupplierInvoiceJournalDraft.id)
            .where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.invoice_id == invoice_id,
                func.coalesce(latest_void_event_type, "") != "VOID_APPROVED",
            )
            .limit(1)
        )
        if active_invoice_draft_id is not None:
            raise HTTPException(
                status_code=409,
                detail="Supplier invoice already has an active or unresolved journal draft",
            )

        journal_idempotency_key = f"ap-invoice:{normalized_key}"
        existing_journal = await self.session.scalar(
            select(JournalEntry.id).where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.idempotency_key == journal_idempotency_key,
            )
        )
        if existing_journal is not None:
            raise HTTPException(status_code=409, detail="Journal idempotency key is already used")

        journal_lines: list[JournalEntryLineCreate] = []
        for coding_line in coding_lines:
            journal_lines.append(
                JournalEntryLineCreate(
                    account_id=coding_line.account_id,
                    description=coding_line.description,
                    debit=Decimal(coding_line.amount),
                    credit=Decimal("0.00"),
                )
            )
        if tax_amount > 0:
            journal_lines.append(
                JournalEntryLineCreate(
                    account_id=coding.tax_component_account_id,
                    description="Invoice tax component — manually selected account",
                    debit=tax_amount,
                    credit=Decimal("0.00"),
                )
            )
        journal_lines.append(
            JournalEntryLineCreate(
                account_id=coding.payable_account_id,
                description=f"Supplier payable — {invoice.invoice_number}",
                debit=Decimal("0.00"),
                credit=total_amount,
            )
        )

        try:
            DomainJournalEntry.from_lines(
                [
                    JournalLine(account_id=line.account_id, debit=line.debit, credit=line.credit)
                    for line in journal_lines
                ]
            )
        except JournalEntryValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        journal_data = JournalEntryCreate(
            fiscal_period_id=data.fiscal_period_id,
            entry_date=data.entry_date,
            reference=invoice.invoice_number,
            description=(invoice.description or "").strip() or f"Supplier invoice {invoice.invoice_number}",
            idempotency_key=journal_idempotency_key,
            lines=journal_lines,
        )
        journal_hash = self._journal_request_hash(journal_data)
        journal_entry = JournalEntry(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            fiscal_period_id=journal_data.fiscal_period_id,
            entry_date=journal_data.entry_date,
            reference=journal_data.reference,
            description=journal_data.description,
            status=JournalEntryStatus.DRAFT,
            idempotency_key=journal_data.idempotency_key,
            idempotency_hash=journal_hash,
            created_by=actor_id,
        )
        last_line_number = max((line.line_number for line in coding_lines), default=0)
        journal_entry.lines = [
            JournalEntryLine(
                id=str(uuid.uuid4()),
                line_number=line.line_number,
                account_id=line.account_id,
                description=line.description,
                debit=line.amount,
                credit=Decimal("0.00"),
            )
            for line in coding_lines
        ]
        if tax_amount > 0:
            journal_entry.lines.append(
                JournalEntryLine(
                    id=str(uuid.uuid4()),
                    line_number=last_line_number + 1,
                    account_id=coding.tax_component_account_id,
                    description="Invoice tax component — manually selected account",
                    debit=tax_amount,
                    credit=Decimal("0.00"),
                )
            )
        journal_entry.lines.append(
            JournalEntryLine(
                id=str(uuid.uuid4()),
                line_number=last_line_number + (2 if tax_amount > 0 else 1),
                account_id=coding.payable_account_id,
                description=f"Supplier payable — {invoice.invoice_number}",
                debit=Decimal("0.00"),
                credit=total_amount,
            )
        )

        draft = SupplierInvoiceJournalDraft(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            invoice_id=invoice_id,
            coding_id=coding.id,
            journal_entry_id=journal_entry.id,
            idempotency_key=normalized_key,
            request_hash=request_hash,
            created_by=actor_id,
            journal_entry=journal_entry,
        )
        self.session.add(journal_entry)
        self.session.add(draft)

        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="JOURNAL_ENTRY_CREATED",
                ),
                entity_type="journal_entry",
                entity_id=journal_entry.id,
                payload=self._journal_audit_payload(journal_entry),
            )
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="SUPPLIER_INVOICE_JOURNAL_DRAFT_CREATED",
                ),
                entity_type="supplier_invoice_journal_draft",
                entity_id=draft.id,
                payload={
                    "invoice_id": invoice_id,
                    "coding_id": coding.id,
                    "journal_entry_id": journal_entry.id,
                    "fiscal_period_id": data.fiscal_period_id,
                    "entry_date": data.entry_date.isoformat(),
                    "currency_code": currency_code,
                    "subtotal": str(subtotal),
                    "tax_component": str(tax_amount),
                    "total": str(total_amount),
                    "idempotency_key": normalized_key,
                    "request_hash": request_hash,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            existing = await self.session.scalar(
                select(SupplierInvoiceJournalDraft)
                .options(self._load_options())
                .where(
                    SupplierInvoiceJournalDraft.organization_id == organization_id,
                    SupplierInvoiceJournalDraft.idempotency_key == normalized_key,
                )
            )
            if existing is not None and existing.invoice_id == invoice_id and existing.request_hash == request_hash:
                return existing
            raise HTTPException(
                status_code=409,
                detail="Supplier invoice journal draft conflicts with existing financial data",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        return draft

    async def get_latest(
        self,
        organization_id: str,
        invoice_id: str,
    ) -> SupplierInvoiceJournalDraft:
        draft = await self.session.scalar(
            select(SupplierInvoiceJournalDraft)
            .options(self._load_options())
            .where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.invoice_id == invoice_id,
            )
            .order_by(
                SupplierInvoiceJournalDraft.created_at.desc(),
                SupplierInvoiceJournalDraft.id.desc(),
            )
            .limit(1)
        )
        if draft is None:
            invoice_exists = await self.session.scalar(
                select(SupplierInvoice.id).where(
                    SupplierInvoice.organization_id == organization_id,
                    SupplierInvoice.id == invoice_id,
                )
            )
            if invoice_exists is None:
                raise HTTPException(status_code=404, detail="Supplier invoice not found")
            raise HTTPException(status_code=404, detail="Supplier invoice journal draft not found")
        return draft


    async def _lock_void_context(
        self,
        organization_id: str,
        invoice_id: str,
        draft_id: str,
    ) -> tuple[SupplierInvoiceJournalDraft, JournalEntry, SupplierInvoice, list[SupplierInvoiceJournalDraftVoidEvent]]:
        draft_ref = await self.session.scalar(
            select(SupplierInvoiceJournalDraft).where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.invoice_id == invoice_id,
                SupplierInvoiceJournalDraft.id == draft_id,
            )
        )
        if draft_ref is None:
            raise HTTPException(status_code=404, detail="Supplier invoice journal draft not found")

        # Keep the same lock order as the database event trigger and the journal
        # posting row update: journal -> invoice -> immutable source link.
        journal = await self.session.scalar(
            select(JournalEntry)
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.id == draft_ref.journal_entry_id,
            )
            .with_for_update()
        )
        if journal is None:
            raise HTTPException(status_code=409, detail="Linked journal entry is missing")

        invoice = await self.session.scalar(
            select(SupplierInvoice)
            .where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.id == invoice_id,
            )
            .with_for_update()
        )
        if invoice is None:
            raise HTTPException(status_code=404, detail="Supplier invoice not found")

        draft = await self.session.scalar(
            select(SupplierInvoiceJournalDraft)
            .where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.invoice_id == invoice_id,
                SupplierInvoiceJournalDraft.id == draft_id,
            )
            .with_for_update()
        )
        if draft is None:
            raise HTTPException(status_code=404, detail="Supplier invoice journal draft not found")

        events = list(
            await self.session.scalars(
                select(SupplierInvoiceJournalDraftVoidEvent)
                .where(
                    SupplierInvoiceJournalDraftVoidEvent.organization_id == organization_id,
                    SupplierInvoiceJournalDraftVoidEvent.draft_id == draft_id,
                )
                .order_by(SupplierInvoiceJournalDraftVoidEvent.sequence_number.asc())
            )
        )
        return draft, journal, invoice, events

    async def request_void(
        self,
        organization_id: str,
        actor_id: str,
        invoice_id: str,
        draft_id: str,
        reason: str,
    ) -> SupplierInvoiceJournalDraftVoidEvent:
        draft, journal, _invoice, events = await self._lock_void_context(
            organization_id, invoice_id, draft_id
        )
        if journal.status != JournalEntryStatus.DRAFT:
            raise HTTPException(status_code=409, detail="Only an unposted journal draft can be voided")
        last_event = events[-1] if events else None
        if last_event is not None and last_event.event_type != "VOID_REJECTED":
            raise HTTPException(status_code=409, detail="A void request is already pending or the draft is voided")
        if actor_id == draft.created_by:
            raise HTTPException(status_code=403, detail="Journal draft creator cannot request its own void")

        event = SupplierInvoiceJournalDraftVoidEvent(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            draft_id=draft_id,
            sequence_number=(last_event.sequence_number + 1) if last_event else 1,
            request_id=str(uuid.uuid4()),
            event_type="VOID_REQUESTED",
            reason=reason.strip(),
            actor_id=actor_id,
        )
        self.session.add(event)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="SUPPLIER_INVOICE_JOURNAL_DRAFT_VOID_REQUESTED",
                ),
                entity_type="supplier_invoice_journal_draft",
                entity_id=draft_id,
                payload={
                    "invoice_id": invoice_id,
                    "journal_entry_id": journal.id,
                    "event_id": event.id,
                    "request_id": event.request_id,
                    "sequence_number": event.sequence_number,
                    "reason": event.reason,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(status_code=409, detail="Journal draft void request conflicts with its current state") from exc
        except Exception:
            await self.session.rollback()
            raise
        return event

    async def decide_void(
        self,
        organization_id: str,
        actor_id: str,
        invoice_id: str,
        draft_id: str,
        approve: bool,
        reason: str,
    ) -> SupplierInvoiceJournalDraftVoidEvent:
        draft, journal, _invoice, events = await self._lock_void_context(
            organization_id, invoice_id, draft_id
        )
        if journal.status != JournalEntryStatus.DRAFT:
            raise HTTPException(status_code=409, detail="Only an unposted journal draft can receive a void decision")
        last_event = events[-1] if events else None
        if last_event is None or last_event.event_type != "VOID_REQUESTED":
            raise HTTPException(status_code=409, detail="There is no pending journal draft void request")
        if actor_id in {draft.created_by, last_event.actor_id}:
            raise HTTPException(
                status_code=403,
                detail="Void decision maker must differ from the journal draft creator and requester",
            )

        event = SupplierInvoiceJournalDraftVoidEvent(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            draft_id=draft_id,
            sequence_number=last_event.sequence_number + 1,
            request_id=last_event.request_id,
            event_type="VOID_APPROVED" if approve else "VOID_REJECTED",
            reason=reason.strip(),
            actor_id=actor_id,
        )
        self.session.add(event)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action=(
                        "SUPPLIER_INVOICE_JOURNAL_DRAFT_VOID_APPROVED"
                        if approve
                        else "SUPPLIER_INVOICE_JOURNAL_DRAFT_VOID_REJECTED"
                    ),
                ),
                entity_type="supplier_invoice_journal_draft",
                entity_id=draft_id,
                payload={
                    "invoice_id": invoice_id,
                    "journal_entry_id": journal.id,
                    "event_id": event.id,
                    "request_id": event.request_id,
                    "sequence_number": event.sequence_number,
                    "reason": event.reason,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(status_code=409, detail="Journal draft void decision conflicts with its current state") from exc
        except Exception:
            await self.session.rollback()
            raise
        return event

    async def get_void_lifecycle(
        self,
        organization_id: str,
        invoice_id: str,
        draft_id: str,
    ) -> dict:
        result = await self.session.execute(
            select(SupplierInvoiceJournalDraft, JournalEntry, SupplierInvoiceJournalDraftVoidEvent)
            .join(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == SupplierInvoiceJournalDraft.organization_id,
                    JournalEntry.id == SupplierInvoiceJournalDraft.journal_entry_id,
                ),
            )
            .outerjoin(
                SupplierInvoiceJournalDraftVoidEvent,
                and_(
                    SupplierInvoiceJournalDraftVoidEvent.organization_id == SupplierInvoiceJournalDraft.organization_id,
                    SupplierInvoiceJournalDraftVoidEvent.draft_id == SupplierInvoiceJournalDraft.id,
                ),
            )
            .where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.invoice_id == invoice_id,
                SupplierInvoiceJournalDraft.id == draft_id,
            )
            .order_by(SupplierInvoiceJournalDraftVoidEvent.sequence_number.asc())
        )
        rows = result.all()
        if not rows:
            invoice_exists = await self.session.scalar(
                select(SupplierInvoice.id).where(
                    SupplierInvoice.organization_id == organization_id,
                    SupplierInvoice.id == invoice_id,
                )
            )
            if invoice_exists is None:
                raise HTTPException(status_code=404, detail="Supplier invoice not found")
            raise HTTPException(status_code=404, detail="Supplier invoice journal draft not found")

        journal = rows[0][1]
        events = [row[2] for row in rows if row[2] is not None]
        last_event = events[-1] if events else None
        if last_event is None or last_event.event_type == "VOID_REJECTED":
            lifecycle_status = "ACTIVE"
        elif last_event.event_type == "VOID_REQUESTED":
            lifecycle_status = "VOID_REQUESTED"
        else:
            lifecycle_status = "VOIDED"

        return {
            "draft_id": draft_id,
            "journal_entry_id": journal.id,
            "journal_status": journal.status.value if hasattr(journal.status, "value") else str(journal.status),
            "lifecycle_status": lifecycle_status,
            "events": events,
        }
