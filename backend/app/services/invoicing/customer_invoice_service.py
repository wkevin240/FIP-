from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.audit_context import AuditContext
from app.domain.ap_aging import ApprovedExposureBucket, add_exposure, empty_bucket_totals
from app.models.customer import Customer
from app.models.customer_invoice import CustomerInvoice, CustomerInvoiceStatus
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.customer_invoice_journal_entry import CustomerInvoiceJournalEntry
from app.models.customer_invoice_journal_entry_void_event import CustomerInvoiceJournalEntryVoidEvent
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.organization import Organization
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.repositories.invoicing.customer_invoice_repository import CustomerInvoiceRepository
from app.schemas.accounting.journal_entry import JournalEntryCreate, JournalEntryLineCreate
from app.services.accounting.journal_entry_service import JournalEntryService
from app.services.accounting.fiscal_period_mutation_guard import lock_open_fiscal_periods_for_dates
from app.schemas.invoicing.customer_invoice import (
    CustomerInvoiceAccountingEntryCreate,
    CustomerInvoiceAccountingEntryVoidDecision,
    CustomerInvoiceAccountingEntryVoidRequest,
    CustomerInvoiceCreate,
    CustomerInvoiceUpdate,
)


class CustomerInvoiceService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = CustomerInvoiceRepository(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _audit_payload(invoice: CustomerInvoice) -> dict:
        return {
            "invoice_id": invoice.id,
            "customer_id": invoice.customer_id,
            "invoice_number": invoice.invoice_number,
            "invoice_date": invoice.invoice_date.isoformat(),
            "due_date": invoice.due_date.isoformat(),
            "currency_code": invoice.currency_code,
            "subtotal": str(invoice.subtotal),
            "tax_amount": str(invoice.tax_amount),
            "total_amount": str(invoice.total_amount),
            "status": invoice.status.value,
            "issued_at": invoice.issued_at.isoformat() if invoice.issued_at else None,
            "issued_by": invoice.issued_by,
        }

    @staticmethod
    def _balance_payload(invoice: CustomerInvoice, allocated_amount: Decimal) -> dict:
        total = Decimal(invoice.total_amount)
        if invoice.status != CustomerInvoiceStatus.ISSUED:
            allocated = Decimal("0.00")
            outstanding = None
            allocation_status = "NOT_ISSUED"
        else:
            allocated = Decimal(allocated_amount)
            outstanding = total - allocated
            if allocated == 0:
                allocation_status = "UNALLOCATED"
            elif outstanding == 0:
                allocation_status = "FULLY_ALLOCATED"
            else:
                allocation_status = "PARTIALLY_ALLOCATED"
        return {
            "id": invoice.id,
            "organization_id": invoice.organization_id,
            "customer_id": invoice.customer_id,
            "invoice_number": invoice.invoice_number,
            "invoice_date": invoice.invoice_date,
            "due_date": invoice.due_date,
            "currency_code": invoice.currency_code,
            "subtotal": Decimal(invoice.subtotal),
            "tax_amount": Decimal(invoice.tax_amount),
            "total_amount": total,
            "status": invoice.status,
            "issued_at": invoice.issued_at,
            "issued_by": invoice.issued_by,
            "created_by": invoice.created_by,
            "updated_by": invoice.updated_by,
            "created_at": invoice.created_at,
            "updated_at": invoice.updated_at,
            "allocated_amount": allocated,
            "outstanding_amount": outstanding,
            "allocation_status": allocation_status,
        }

    async def get(self, organization_id: str, invoice_id: str) -> CustomerInvoice:
        invoice = await self.repository.get(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        return invoice

    async def get_with_balance(self, organization_id: str, invoice_id: str) -> dict:
        invoice = await self.repository.get(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        allocated = await self.repository.sum_allocated_for_invoice(organization_id, invoice_id)
        return self._balance_payload(invoice, allocated)

    async def list(
        self,
        organization_id: str,
        *,
        skip: int,
        limit: int,
        customer_id: str | None = None,
        invoice_status: CustomerInvoiceStatus | None = None,
        due_before: date | None = None,
    ) -> list[CustomerInvoice]:
        return await self.repository.list(
            organization_id,
            skip=skip,
            limit=limit,
            customer_id=customer_id,
            status=invoice_status,
            due_before=due_before,
        )

    async def list_with_balance(
        self,
        organization_id: str,
        *,
        skip: int,
        limit: int,
        customer_id: str | None = None,
        invoice_status: CustomerInvoiceStatus | None = None,
        due_before: date | None = None,
    ) -> list[dict]:
        rows = await self.repository.list_with_allocated(
            organization_id,
            skip=skip,
            limit=limit,
            customer_id=customer_id,
            status=invoice_status,
            due_before=due_before,
        )
        return [self._balance_payload(invoice, allocated) for invoice, allocated in rows]

    async def approved_exposure_aging(self, organization_id: str, as_of_date: date) -> list[dict]:
        invoices = await self.repository.list_issued_for_exposure(organization_id)
        grouped: dict[tuple[str, str], dict] = {}

        for invoice, allocated_amount in invoices:
            outstanding = (
                Decimal(invoice.total_amount) - Decimal(allocated_amount)
            ).quantize(Decimal("0.01"))
            if outstanding < 0:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Customer invoice allocations exceed its issued amount",
                )
            if outstanding == 0:
                continue
            key = (invoice.customer_id, invoice.currency_code)
            row = grouped.setdefault(
                key,
                {
                    "customer_id": invoice.customer_id,
                    "customer_name": invoice.customer.legal_name,
                    "currency_code": invoice.currency_code,
                    "buckets": empty_bucket_totals(),
                },
            )
            add_exposure(
                row["buckets"],
                due_date=invoice.due_date,
                as_of_date=as_of_date,
                amount=outstanding,
            )

        result = []
        for row in grouped.values():
            buckets = row["buckets"]
            result.append(
                {
                    "customer_id": row["customer_id"],
                    "customer_name": row["customer_name"],
                    "currency_code": row["currency_code"],
                    "current_amount": buckets[ApprovedExposureBucket.CURRENT],
                    "overdue_1_30_amount": buckets[ApprovedExposureBucket.OVERDUE_1_30],
                    "overdue_31_60_amount": buckets[ApprovedExposureBucket.OVERDUE_31_60],
                    "overdue_61_90_amount": buckets[ApprovedExposureBucket.OVERDUE_61_90],
                    "overdue_90_plus_amount": buckets[ApprovedExposureBucket.OVERDUE_90_PLUS],
                    "total_amount": sum(buckets.values(), Decimal("0.00")),
                }
            )
        return sorted(result, key=lambda row: (row["customer_id"], row["currency_code"]))

    async def create(self, organization_id: str, actor_id: str, data: CustomerInvoiceCreate) -> CustomerInvoice:
        await lock_open_fiscal_periods_for_dates(self.session, organization_id, [data.invoice_date])
        customer = await self.session.scalar(
            select(Customer).where(
                Customer.organization_id == organization_id,
                Customer.id == data.customer_id,
            )
        )
        if customer is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")
        if not customer.is_active:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Cannot invoice an inactive customer")

        invoice = CustomerInvoice(
            organization_id=organization_id,
            customer_id=data.customer_id,
            invoice_number=data.invoice_number,
            invoice_date=data.invoice_date,
            due_date=data.due_date,
            currency_code=data.currency_code,
            subtotal=data.subtotal,
            tax_amount=data.tax_amount,
            total_amount=data.total_amount,
            status=CustomerInvoiceStatus.DRAFT,
            created_by=actor_id,
            updated_by=actor_id,
        )
        self.repository.add(invoice)
        await self._persist_with_audit(invoice, organization_id, actor_id, "CUSTOMER_INVOICE_CREATED")
        await self.session.refresh(invoice)
        return invoice

    async def update(
        self,
        organization_id: str,
        invoice_id: str,
        actor_id: str,
        data: CustomerInvoiceUpdate,
    ) -> CustomerInvoice:
        invoice_snapshot = await self.repository.get(organization_id, invoice_id)
        if invoice_snapshot is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")

        changes = data.model_dump(exclude_unset=True)
        if not changes:
            return invoice_snapshot
        if any(value is None for value in changes.values()):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invoice fields cannot be cleared")

        proposed_invoice_date = changes.get("invoice_date", invoice_snapshot.invoice_date)
        await lock_open_fiscal_periods_for_dates(
            self.session,
            organization_id,
            [invoice_snapshot.invoice_date, proposed_invoice_date],
        )

        invoice = await self.repository.get_for_update(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        if invoice.invoice_date != invoice_snapshot.invoice_date:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Invoice date changed concurrently; reload the invoice and retry",
            )
        if invoice.status != CustomerInvoiceStatus.DRAFT:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only draft invoices can be updated")

        candidate = {
            "invoice_number": invoice.invoice_number,
            "invoice_date": invoice.invoice_date,
            "due_date": invoice.due_date,
            "currency_code": invoice.currency_code,
            "subtotal": Decimal(invoice.subtotal),
            "tax_amount": Decimal(invoice.tax_amount),
            "total_amount": Decimal(invoice.total_amount),
        }
        candidate.update(changes)
        if candidate["due_date"] < candidate["invoice_date"]:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="due_date must be on or after invoice_date")
        if candidate["subtotal"] + candidate["tax_amount"] != candidate["total_amount"]:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="total_amount must equal subtotal plus tax_amount")

        for field, value in changes.items():
            setattr(invoice, field, value)
        invoice.updated_by = actor_id
        await self._persist_with_audit(invoice, organization_id, actor_id, "CUSTOMER_INVOICE_UPDATED")
        await self.session.refresh(invoice)
        return invoice

    async def issue(self, organization_id: str, invoice_id: str, actor_id: str) -> CustomerInvoice:
        invoice_snapshot = await self.repository.get(organization_id, invoice_id)
        if invoice_snapshot is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        await lock_open_fiscal_periods_for_dates(
            self.session,
            organization_id,
            [invoice_snapshot.invoice_date],
        )

        invoice = await self.repository.get_for_update(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        if invoice.invoice_date != invoice_snapshot.invoice_date:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Invoice date changed concurrently; reload the invoice and retry",
            )
        if invoice.status != CustomerInvoiceStatus.DRAFT:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only draft invoices can be issued")
        if invoice.created_by == actor_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invoice creator cannot issue the same invoice")

        invoice.status = CustomerInvoiceStatus.ISSUED
        invoice.issued_by = actor_id
        invoice.issued_at = datetime.now(timezone.utc)
        invoice.updated_by = actor_id
        await self._persist_with_audit(invoice, organization_id, actor_id, "CUSTOMER_INVOICE_ISSUED")
        await self.session.refresh(invoice)
        return invoice

    async def create_accounting_entry(
        self,
        organization_id: str,
        actor_id: str,
        invoice_id: str,
        mapping: CustomerInvoiceAccountingEntryCreate,
    ):
        invoice_snapshot = await self.repository.get(organization_id, invoice_id)
        if invoice_snapshot is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        if invoice_snapshot.status != CustomerInvoiceStatus.ISSUED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only issued invoices can be transferred to accounting",
            )
        if actor_id in {invoice_snapshot.created_by, invoice_snapshot.issued_by}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invoice creator and issuer cannot create its accounting journal",
            )

        account_ids = [mapping.receivable_account_id, mapping.revenue_account_id]
        if invoice_snapshot.tax_amount > 0:
            if not mapping.tax_account_id:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="tax_account_id is required when tax_amount is greater than zero",
                )
            account_ids.append(mapping.tax_account_id)
        elif mapping.tax_account_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="tax_account_id must be omitted when tax_amount is zero",
            )

        if len(set(account_ids)) != len(account_ids):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Receivable, revenue and tax accounts must be different",
            )

        functional_currency = await self.session.scalar(
            select(Organization.functional_currency_code).where(Organization.id == organization_id)
        )
        if functional_currency is None or functional_currency != invoice_snapshot.currency_code:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Customer invoice currency must equal the configured organization functional currency",
            )

        # Lock order: fiscal period -> invoice -> journal/source link. The
        # posting and void-event triggers use the same fiscal-period-first order.
        period = await self.session.scalar(
            select(FiscalPeriod)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == mapping.fiscal_period_id,
            )
            .with_for_update()
        )
        if period is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Fiscal period not found")

        invoice = await self.repository.get_for_update(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        if invoice.status != CustomerInvoiceStatus.ISSUED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Customer invoice status changed before accounting journal creation",
            )
        if actor_id in {invoice.created_by, invoice.issued_by}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invoice creator and issuer cannot create its accounting journal",
            )
        if (
            invoice.invoice_number != invoice_snapshot.invoice_number
            or invoice.invoice_date != invoice_snapshot.invoice_date
            or invoice.currency_code != invoice_snapshot.currency_code
            or invoice.subtotal != invoice_snapshot.subtotal
            or invoice.tax_amount != invoice_snapshot.tax_amount
            or invoice.total_amount != invoice_snapshot.total_amount
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Customer invoice financial fields changed during accounting journal preparation",
            )

        lines = [
            JournalEntryLineCreate(
                account_id=mapping.receivable_account_id,
                description=f"Receivable - customer invoice {invoice.invoice_number}",
                debit=invoice.total_amount,
                credit=Decimal("0.00"),
            ),
        ]
        if invoice.subtotal > 0:
            lines.append(
                JournalEntryLineCreate(
                    account_id=mapping.revenue_account_id,
                    description=f"Revenue - customer invoice {invoice.invoice_number}",
                    debit=Decimal("0.00"),
                    credit=invoice.subtotal,
                )
            )
        if invoice.tax_amount > 0:
            lines.append(
                JournalEntryLineCreate(
                    account_id=mapping.tax_account_id,
                    description=f"Tax payable - customer invoice {invoice.invoice_number}",
                    debit=Decimal("0.00"),
                    credit=invoice.tax_amount,
                )
            )

        latest_link = await self.session.scalar(
            select(CustomerInvoiceJournalEntry)
            .where(
                CustomerInvoiceJournalEntry.organization_id == organization_id,
                CustomerInvoiceJournalEntry.invoice_id == invoice.id,
            )
            .order_by(CustomerInvoiceJournalEntry.version_number.desc())
            .limit(1)
        )
        journal_service = JournalEntryService(self.session)
        version_number = 1

        if latest_link is not None:
            latest_event_type = await self.session.scalar(
                select(CustomerInvoiceJournalEntryVoidEvent.event_type)
                .where(
                    CustomerInvoiceJournalEntryVoidEvent.organization_id == organization_id,
                    CustomerInvoiceJournalEntryVoidEvent.source_link_id == latest_link.id,
                )
                .order_by(CustomerInvoiceJournalEntryVoidEvent.sequence_number.desc())
                .limit(1)
            )
            latest_journal = await journal_service.get(organization_id, latest_link.journal_entry_id)

            if latest_event_type == "VOID_REQUESTED":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Customer-invoice journal void request is awaiting a decision",
                )

            if latest_event_type == "VOID_APPROVED":
                if latest_journal.status != JournalEntryStatus.DRAFT:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Only an approved, unposted customer-invoice journal can be replaced",
                    )
                prior_actor_ids = list(
                    await self.session.scalars(
                        select(CustomerInvoiceJournalEntryVoidEvent.actor_id)
                        .where(
                            CustomerInvoiceJournalEntryVoidEvent.organization_id == organization_id,
                            CustomerInvoiceJournalEntryVoidEvent.source_link_id == latest_link.id,
                        )
                        .order_by(CustomerInvoiceJournalEntryVoidEvent.sequence_number.desc())
                        .limit(2)
                    )
                )
                if actor_id in {latest_link.created_by, *prior_actor_ids}:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Replacement journal creator must differ from the prior creator, requester and decision maker",
                    )
                version_number = latest_link.version_number + 1
            else:
                version_number = latest_link.version_number
                existing_request = JournalEntryCreate(
                    fiscal_period_id=mapping.fiscal_period_id,
                    entry_date=invoice.invoice_date,
                    reference=invoice.invoice_number,
                    description=f"Accounting recognition of customer invoice {invoice.invoice_number}",
                    idempotency_key=f"customer-invoice:{invoice.id}:recognition:v{version_number}",
                    lines=lines,
                )
                request_hash = JournalEntryService._request_hash(existing_request)
                if latest_link.request_hash != request_hash:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Customer invoice already has a source-linked journal with a different accounting mapping",
                    )
                if latest_journal.status == JournalEntryStatus.REVERSED:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="A reversed posted customer-invoice journal requires a separate correction workflow",
                    )
                return latest_journal

        entry_data = JournalEntryCreate(
            fiscal_period_id=mapping.fiscal_period_id,
            entry_date=invoice.invoice_date,
            reference=invoice.invoice_number,
            description=f"Accounting recognition of customer invoice {invoice.invoice_number}",
            idempotency_key=f"customer-invoice:{invoice.id}:recognition:v{version_number}",
            lines=lines,
        )
        request_hash = JournalEntryService._request_hash(entry_data)

        try:
            entry = await journal_service.create(
                organization_id,
                actor_id,
                entry_data,
                commit=False,
            )
            if entry.created_by != actor_id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="An existing unlinked customer-invoice journal was created by another user",
                )

            source_link = CustomerInvoiceJournalEntry(
                organization_id=organization_id,
                invoice_id=invoice.id,
                version_number=version_number,
                journal_entry_id=entry.id,
                receivable_account_id=mapping.receivable_account_id,
                revenue_account_id=mapping.revenue_account_id,
                tax_account_id=mapping.tax_account_id,
                idempotency_key=entry_data.idempotency_key,
                request_hash=request_hash,
                created_by=actor_id,
            )
            self.session.add(source_link)
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="CUSTOMER_INVOICE_ACCOUNTING_ENTRY_LINKED",
                ),
                entity_type="customer_invoice_journal_entry",
                entity_id=source_link.id,
                payload={
                    "invoice_id": invoice.id,
                    "journal_entry_id": entry.id,
                    "version_number": version_number,
                    "supersedes_source_link_id": latest_link.id if latest_link is not None else None,
                    "fiscal_period_id": entry.fiscal_period_id,
                    "receivable_account_id": mapping.receivable_account_id,
                    "revenue_account_id": mapping.revenue_account_id,
                    "tax_account_id": mapping.tax_account_id,
                    "request_hash": request_hash,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Customer invoice accounting provenance conflicts with existing data",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        return await journal_service.get(organization_id, entry.id)

    async def get_accounting_entry(self, organization_id: str, invoice_id: str):
        invoice = await self.repository.get(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        source_link = await self.session.scalar(
            select(CustomerInvoiceJournalEntry)
            .where(
                CustomerInvoiceJournalEntry.organization_id == organization_id,
                CustomerInvoiceJournalEntry.invoice_id == invoice_id,
            )
            .order_by(CustomerInvoiceJournalEntry.version_number.desc())
            .limit(1)
        )
        if source_link is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Customer invoice has no source-linked accounting journal",
            )
        return await JournalEntryService(self.session).get(organization_id, source_link.journal_entry_id)

    async def _lock_accounting_entry_void_context(
        self,
        organization_id: str,
        invoice_id: str,
        journal_entry_id: str,
    ):
        source_ref = await self.session.scalar(
            select(CustomerInvoiceJournalEntry).where(
                CustomerInvoiceJournalEntry.organization_id == organization_id,
                CustomerInvoiceJournalEntry.invoice_id == invoice_id,
                CustomerInvoiceJournalEntry.journal_entry_id == journal_entry_id,
            )
        )
        if source_ref is None:
            invoice_exists = await self.session.scalar(
                select(CustomerInvoice.id).where(
                    CustomerInvoice.organization_id == organization_id,
                    CustomerInvoice.id == invoice_id,
                )
            )
            if invoice_exists is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice journal version not found")

        # Match the database trigger and posting lock order: period -> journal -> invoice -> source link.
        journal_period_id = await self.session.scalar(
            select(JournalEntry.fiscal_period_id).where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.id == source_ref.journal_entry_id,
            )
        )
        if journal_period_id is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Linked journal entry is missing")
        period = await self.session.scalar(
            select(FiscalPeriod)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == journal_period_id,
            )
            .with_for_update()
        )
        if period is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Linked journal fiscal period is missing")

        journal = await self.session.scalar(
            select(JournalEntry)
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.id == source_ref.journal_entry_id,
            )
            .with_for_update()
        )
        if journal is None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Linked journal entry is missing")

        invoice = await self.repository.get_for_update(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")

        source_link = await self.session.scalar(
            select(CustomerInvoiceJournalEntry)
            .where(
                CustomerInvoiceJournalEntry.organization_id == organization_id,
                CustomerInvoiceJournalEntry.invoice_id == invoice_id,
                CustomerInvoiceJournalEntry.journal_entry_id == journal_entry_id,
            )
            .with_for_update()
        )
        if source_link is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice journal version not found")

        events = list(
            await self.session.scalars(
                select(CustomerInvoiceJournalEntryVoidEvent)
                .where(
                    CustomerInvoiceJournalEntryVoidEvent.organization_id == organization_id,
                    CustomerInvoiceJournalEntryVoidEvent.source_link_id == source_link.id,
                )
                .order_by(CustomerInvoiceJournalEntryVoidEvent.sequence_number.asc())
            )
        )
        return source_link, journal, invoice, events

    async def request_accounting_entry_void(
        self,
        organization_id: str,
        actor_id: str,
        invoice_id: str,
        journal_entry_id: str,
        reason: str,
    ) -> CustomerInvoiceJournalEntryVoidEvent:
        source_link, journal, _invoice, events = await self._lock_accounting_entry_void_context(
            organization_id, invoice_id, journal_entry_id
        )
        if journal.status != JournalEntryStatus.DRAFT:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only an unposted customer-invoice journal can be voided")
        last_event = events[-1] if events else None
        if last_event is not None and last_event.event_type != "VOID_REJECTED":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A void request is already pending or approved")
        if actor_id == source_link.created_by:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Journal creator cannot request its own void")

        event = CustomerInvoiceJournalEntryVoidEvent(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            source_link_id=source_link.id,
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
                    action="CUSTOMER_INVOICE_ACCOUNTING_ENTRY_VOID_REQUESTED",
                ),
                entity_type="customer_invoice_journal_entry",
                entity_id=source_link.id,
                payload={
                    "invoice_id": invoice_id,
                    "journal_entry_id": journal_entry_id,
                    "version_number": source_link.version_number,
                    "event_id": event.id,
                    "request_id": event.request_id,
                    "sequence_number": event.sequence_number,
                    "reason": event.reason,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Customer-invoice journal void request conflicts with its current state") from exc
        except Exception:
            await self.session.rollback()
            raise
        return event

    async def decide_accounting_entry_void(
        self,
        organization_id: str,
        actor_id: str,
        invoice_id: str,
        journal_entry_id: str,
        approve: bool,
        reason: str,
    ) -> CustomerInvoiceJournalEntryVoidEvent:
        source_link, journal, _invoice, events = await self._lock_accounting_entry_void_context(
            organization_id, invoice_id, journal_entry_id
        )
        if journal.status != JournalEntryStatus.DRAFT:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only an unposted customer-invoice journal can receive a void decision")
        last_event = events[-1] if events else None
        if last_event is None or last_event.event_type != "VOID_REQUESTED":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="There is no pending customer-invoice journal void request")
        if actor_id in {source_link.created_by, last_event.actor_id}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Void decision maker must differ from the journal creator and requester",
            )

        event = CustomerInvoiceJournalEntryVoidEvent(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            source_link_id=source_link.id,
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
                        "CUSTOMER_INVOICE_ACCOUNTING_ENTRY_VOID_APPROVED"
                        if approve
                        else "CUSTOMER_INVOICE_ACCOUNTING_ENTRY_VOID_REJECTED"
                    ),
                ),
                entity_type="customer_invoice_journal_entry",
                entity_id=source_link.id,
                payload={
                    "invoice_id": invoice_id,
                    "journal_entry_id": journal_entry_id,
                    "version_number": source_link.version_number,
                    "event_id": event.id,
                    "request_id": event.request_id,
                    "sequence_number": event.sequence_number,
                    "reason": event.reason,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Customer-invoice journal void decision conflicts with its current state") from exc
        except Exception:
            await self.session.rollback()
            raise
        return event

    async def get_accounting_entry_void_lifecycle(
        self,
        organization_id: str,
        invoice_id: str,
        journal_entry_id: str,
    ) -> dict:
        source_link = await self.session.scalar(
            select(CustomerInvoiceJournalEntry).where(
                CustomerInvoiceJournalEntry.organization_id == organization_id,
                CustomerInvoiceJournalEntry.invoice_id == invoice_id,
                CustomerInvoiceJournalEntry.journal_entry_id == journal_entry_id,
            )
        )
        if source_link is None:
            invoice_exists = await self.session.scalar(
                select(CustomerInvoice.id).where(
                    CustomerInvoice.organization_id == organization_id,
                    CustomerInvoice.id == invoice_id,
                )
            )
            if invoice_exists is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice journal version not found")

        journal = await JournalEntryService(self.session).get(organization_id, journal_entry_id)
        events = list(
            await self.session.scalars(
                select(CustomerInvoiceJournalEntryVoidEvent)
                .where(
                    CustomerInvoiceJournalEntryVoidEvent.organization_id == organization_id,
                    CustomerInvoiceJournalEntryVoidEvent.source_link_id == source_link.id,
                )
                .order_by(CustomerInvoiceJournalEntryVoidEvent.sequence_number.asc())
            )
        )
        last_event = events[-1] if events else None
        if last_event is None or last_event.event_type == "VOID_REJECTED":
            lifecycle_status = "ACTIVE"
        elif last_event.event_type == "VOID_REQUESTED":
            lifecycle_status = "VOID_REQUESTED"
        else:
            lifecycle_status = "VOIDED"

        return {
            "source_link_id": source_link.id,
            "version_number": source_link.version_number,
            "journal_entry_id": journal_entry_id,
            "journal_status": journal.status.value if hasattr(journal.status, "value") else str(journal.status),
            "lifecycle_status": lifecycle_status,
            "events": events,
        }

    async def _persist_with_audit(
        self,
        invoice: CustomerInvoice,
        organization_id: str,
        actor_id: str,
        action: str,
    ) -> None:
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(organization_id=organization_id, actor_id=actor_id, action=action),
                entity_type="customer_invoice",
                entity_id=invoice.id,
                payload=self._audit_payload(invoice),
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Customer invoice conflicts with existing data") from exc
        except Exception:
            await self.session.rollback()
            raise
