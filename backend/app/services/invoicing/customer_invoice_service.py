from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.audit_context import AuditContext
from app.models.customer import Customer
from app.models.customer_invoice import CustomerInvoice, CustomerInvoiceStatus
from app.models.customer_invoice_journal_entry import CustomerInvoiceJournalEntry
from app.models.organization import Organization
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.repositories.invoicing.customer_invoice_repository import CustomerInvoiceRepository
from app.schemas.accounting.journal_entry import JournalEntryCreate, JournalEntryLineCreate
from app.services.accounting.journal_entry_service import JournalEntryService
from app.schemas.invoicing.customer_invoice import (
    CustomerInvoiceAccountingEntryCreate,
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

    async def create(self, organization_id: str, actor_id: str, data: CustomerInvoiceCreate) -> CustomerInvoice:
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
        invoice = await self.repository.get_for_update(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        if invoice.status != CustomerInvoiceStatus.DRAFT:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only draft invoices can be updated")

        changes = data.model_dump(exclude_unset=True)
        if not changes:
            return invoice
        if any(value is None for value in changes.values()):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invoice fields cannot be cleared")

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
        invoice = await self.repository.get_for_update(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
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
        invoice = await self.repository.get_for_update(organization_id, invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        if invoice.status != CustomerInvoiceStatus.ISSUED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only issued invoices can be transferred to accounting",
            )
        if actor_id in {invoice.created_by, invoice.issued_by}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invoice creator and issuer cannot create its accounting journal",
            )

        account_ids = [mapping.receivable_account_id, mapping.revenue_account_id]
        if invoice.tax_amount > 0:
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
        if functional_currency is None or functional_currency != invoice.currency_code:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Customer invoice currency must equal the configured organization functional currency",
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

        entry_data = JournalEntryCreate(
            fiscal_period_id=mapping.fiscal_period_id,
            entry_date=invoice.invoice_date,
            reference=invoice.invoice_number,
            description=f"Accounting recognition of customer invoice {invoice.invoice_number}",
            idempotency_key=f"customer-invoice:{invoice.id}:recognition:v1",
            lines=lines,
        )
        request_hash = JournalEntryService._request_hash(entry_data)
        existing_link = await self.session.scalar(
            select(CustomerInvoiceJournalEntry).where(
                CustomerInvoiceJournalEntry.organization_id == organization_id,
                CustomerInvoiceJournalEntry.invoice_id == invoice.id,
            )
        )
        journal_service = JournalEntryService(self.session)
        if existing_link is not None:
            if existing_link.request_hash != request_hash:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Customer invoice already has a source-linked journal with a different accounting mapping",
                )
            return await journal_service.get(organization_id, existing_link.journal_entry_id)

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
            select(CustomerInvoiceJournalEntry).where(
                CustomerInvoiceJournalEntry.organization_id == organization_id,
                CustomerInvoiceJournalEntry.invoice_id == invoice_id,
            )
        )
        if source_link is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Customer invoice has no source-linked accounting journal",
            )
        return await JournalEntryService(self.session).get(organization_id, source_link.journal_entry_id)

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
