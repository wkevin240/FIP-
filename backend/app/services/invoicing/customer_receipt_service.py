import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.audit_context import AuditContext
from app.models.customer import Customer
from app.models.customer_invoice import CustomerInvoice, CustomerInvoiceStatus
from app.models.customer_receipt import CustomerReceipt
from app.models.customer_receipt_allocation import CustomerReceiptAllocation
from app.models.customer_receipt_allocation_reversal import CustomerReceiptAllocationReversal
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.services.accounting.fiscal_period_mutation_lock import (
    lock_open_fiscal_periods_for_dates,
)
from app.repositories.invoicing.customer_receipt_repository import CustomerReceiptRepository
from app.schemas.invoicing.customer_receipt import (
    CustomerReceiptAllocationCreate,
    CustomerReceiptAllocationReversalCreate,
    CustomerReceiptCreate,
)


class CustomerReceiptService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = CustomerReceiptRepository(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _receipt_payload(receipt: CustomerReceipt, allocated_amount: Decimal) -> dict:
        amount = Decimal(receipt.amount)
        allocated = Decimal(allocated_amount)
        unapplied = amount - allocated
        if allocated == 0:
            allocation_status = "UNAPPLIED"
        elif unapplied == 0:
            allocation_status = "FULLY_APPLIED"
        else:
            allocation_status = "PARTIALLY_APPLIED"
        return {
            "id": receipt.id,
            "organization_id": receipt.organization_id,
            "customer_id": receipt.customer_id,
            "receipt_number": receipt.receipt_number,
            "receipt_date": receipt.receipt_date,
            "currency_code": receipt.currency_code,
            "amount": amount,
            "created_by": receipt.created_by,
            "created_at": receipt.created_at,
            "allocated_amount": allocated,
            "unapplied_amount": unapplied,
            "allocation_status": allocation_status,
        }

    @staticmethod
    def _allocation_hash(
        organization_id: str,
        receipt_id: str,
        invoice_id: str,
        amount: Decimal,
    ) -> str:
        payload = {
            "organization_id": organization_id,
            "receipt_id": receipt_id,
            "invoice_id": invoice_id,
            "amount": format(Decimal(amount), ".2f"),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _receipt_audit_payload(receipt: CustomerReceipt) -> dict:
        return {
            "receipt_id": receipt.id,
            "customer_id": receipt.customer_id,
            "receipt_number": receipt.receipt_number,
            "receipt_date": receipt.receipt_date.isoformat(),
            "currency_code": receipt.currency_code,
            "amount": str(receipt.amount),
        }

    @staticmethod
    def _allocation_audit_payload(allocation: CustomerReceiptAllocation) -> dict:
        return {
            "allocation_id": allocation.id,
            "receipt_id": allocation.receipt_id,
            "invoice_id": allocation.invoice_id,
            "customer_id": allocation.customer_id,
            "amount": str(allocation.amount),
            "idempotency_key": allocation.idempotency_key,
            "idempotency_hash": allocation.idempotency_hash,
            "allocated_at": allocation.allocated_at.isoformat(),
        }

    async def create(
        self,
        organization_id: str,
        actor_id: str,
        data: CustomerReceiptCreate,
    ) -> dict:
        customer = await self.session.scalar(
            select(Customer).where(
                Customer.organization_id == organization_id,
                Customer.id == data.customer_id,
            )
        )
        if customer is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer not found")

        await lock_open_fiscal_periods_for_dates(
            self.session, organization_id, [data.receipt_date]
        )
        receipt = CustomerReceipt(
            organization_id=organization_id,
            customer_id=data.customer_id,
            receipt_number=data.receipt_number,
            receipt_date=data.receipt_date,
            currency_code=data.currency_code,
            amount=data.amount,
            created_by=actor_id,
        )
        self.repository.add_receipt(receipt)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(organization_id=organization_id, actor_id=actor_id, action="CUSTOMER_RECEIPT_RECORDED"),
                entity_type="customer_receipt",
                entity_id=receipt.id,
                payload=self._receipt_audit_payload(receipt),
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Customer receipt conflicts with existing data",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise
        await self.session.refresh(receipt)
        return self._receipt_payload(receipt, Decimal("0.00"))

    async def list(
        self,
        organization_id: str,
        *,
        skip: int,
        limit: int,
        customer_id: str | None = None,
    ) -> list[dict]:
        rows = await self.repository.list_with_allocated(
            organization_id,
            skip=skip,
            limit=limit,
            customer_id=customer_id,
        )
        return [self._receipt_payload(receipt, allocated) for receipt, allocated in rows]

    async def get(self, organization_id: str, receipt_id: str) -> dict:
        receipt = await self.repository.get_receipt(organization_id, receipt_id)
        if receipt is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer receipt not found")
        allocated = await self.repository.sum_allocated_for_receipt(organization_id, receipt_id)
        allocations = await self.repository.list_allocations_for_receipt(organization_id, receipt_id)
        reversals = await self.repository.list_reversals_for_receipt(organization_id, receipt_id)
        payload = self._receipt_payload(receipt, allocated)
        payload["allocations"] = allocations
        payload["reversals"] = reversals
        return payload

    async def allocate(
        self,
        organization_id: str,
        actor_id: str,
        receipt_id: str,
        data: CustomerReceiptAllocationCreate,
    ) -> CustomerReceiptAllocation:
        request_hash = self._allocation_hash(organization_id, receipt_id, data.invoice_id, data.amount)
        existing = await self.repository.get_allocation_by_key(organization_id, data.idempotency_key)
        if existing is not None:
            if existing.idempotency_hash == request_hash:
                return existing
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Idempotency key was already used for a different allocation")

        receipt_date = await self.session.scalar(
            select(CustomerReceipt.receipt_date).where(
                CustomerReceipt.organization_id == organization_id,
                CustomerReceipt.id == receipt_id,
            )
        )
        if receipt_date is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer receipt not found")
        invoice_date = await self.session.scalar(
            select(CustomerInvoice.invoice_date).where(
                CustomerInvoice.organization_id == organization_id,
                CustomerInvoice.id == data.invoice_id,
            )
        )
        if invoice_date is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        await lock_open_fiscal_periods_for_dates(self.session, organization_id, [receipt_date, invoice_date])
        receipt = await self.repository.get_receipt_for_update(organization_id, receipt_id)
        if receipt is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer receipt not found")
        invoice = await self.repository.get_invoice_for_update(organization_id, data.invoice_id)
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")

        request_hash = self._allocation_hash(organization_id, receipt_id, data.invoice_id, data.amount)
        existing = await self.repository.get_allocation_by_key(organization_id, data.idempotency_key)
        if existing is not None:
            if existing.idempotency_hash == request_hash:
                return existing
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Idempotency key was already used for a different allocation",
            )

        if invoice.status != CustomerInvoiceStatus.ISSUED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only issued customer invoices can receive allocations",
            )
        if receipt.customer_id != invoice.customer_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Receipt and invoice must belong to the same customer",
            )
        if receipt.currency_code != invoice.currency_code:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Receipt and invoice currencies must match",
            )

        receipt_allocated = await self.repository.sum_allocated_for_receipt(organization_id, receipt_id)
        invoice_allocated = await self.repository.sum_allocated_for_invoice(organization_id, data.invoice_id)
        receipt_available = Decimal(receipt.amount) - receipt_allocated
        invoice_outstanding = Decimal(invoice.total_amount) - invoice_allocated
        if data.amount > receipt_available:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Allocation exceeds the receipt's unapplied amount",
            )
        if data.amount > invoice_outstanding:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Allocation exceeds the invoice's outstanding amount",
            )

        allocation = CustomerReceiptAllocation(
            organization_id=organization_id,
            receipt_id=receipt_id,
            invoice_id=data.invoice_id,
            customer_id=receipt.customer_id,
            amount=data.amount,
            idempotency_key=data.idempotency_key,
            idempotency_hash=request_hash,
            allocated_by=actor_id,
            allocated_at=datetime.now(timezone.utc),
        )
        self.repository.add_allocation(allocation)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(organization_id=organization_id, actor_id=actor_id, action="CUSTOMER_RECEIPT_ALLOCATED"),
                entity_type="customer_receipt_allocation",
                entity_id=allocation.id,
                payload=self._allocation_audit_payload(allocation),
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            existing = await self.repository.get_allocation_by_key(organization_id, data.idempotency_key)
            if existing is not None:
                if existing.idempotency_hash == request_hash:
                    return existing
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency key was already used for a different allocation",
                ) from exc
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Allocation conflicts with the current receipt or invoice balance",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise
        await self.session.refresh(allocation)
        return allocation

    @staticmethod
    def _reversal_audit_payload(reversal: CustomerReceiptAllocationReversal) -> dict:
        return {
            "reversal_id": reversal.id,
            "allocation_id": reversal.allocation_id,
            "receipt_id": reversal.receipt_id,
            "invoice_id": reversal.invoice_id,
            "customer_id": reversal.customer_id,
            "amount": str(reversal.amount),
            "reason": reversal.reason,
            "reversed_at": reversal.reversed_at.isoformat(),
        }

    async def reverse_allocation(
        self,
        organization_id: str,
        actor_id: str,
        receipt_id: str,
        allocation_id: str,
        data: CustomerReceiptAllocationReversalCreate,
    ) -> CustomerReceiptAllocationReversal:
        allocation_reference = await self.repository.get_allocation_for_receipt(
            organization_id, receipt_id, allocation_id
        )
        if allocation_reference is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Customer receipt allocation not found",
            )

        receipt_date = await self.session.scalar(
            select(CustomerReceipt.receipt_date).where(
                CustomerReceipt.organization_id == organization_id,
                CustomerReceipt.id == receipt_id,
            )
        )
        invoice_date = await self.session.scalar(
            select(CustomerInvoice.invoice_date).where(
                CustomerInvoice.organization_id == organization_id,
                CustomerInvoice.id == allocation_reference.invoice_id,
            )
        )
        if receipt_date is None or invoice_date is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer receipt or invoice not found")
        await lock_open_fiscal_periods_for_dates(self.session, organization_id, [receipt_date, invoice_date])
        receipt = await self.repository.get_receipt_for_update(organization_id, receipt_id)
        if receipt is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer receipt not found")
        invoice = await self.repository.get_invoice_for_update(
            organization_id, allocation_reference.invoice_id
        )
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer invoice not found")
        allocation = await self.repository.get_allocation_for_receipt_for_update(
            organization_id, receipt_id, allocation_id
        )
        if allocation is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Customer receipt allocation not found",
            )
        if allocation.allocated_by == actor_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Allocation creator cannot reverse the same allocation",
            )

        existing = await self.repository.get_reversal_by_allocation(organization_id, allocation_id)
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Customer receipt allocation has already been reversed",
            )

        reversal = CustomerReceiptAllocationReversal(
            organization_id=organization_id,
            allocation_id=allocation.id,
            receipt_id=receipt_id,
            invoice_id=invoice.id,
            customer_id=allocation.customer_id,
            amount=Decimal(allocation.amount),
            reason=data.reason,
            reversed_by=actor_id,
            reversed_at=datetime.now(timezone.utc),
        )
        self.repository.add_reversal(reversal)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="CUSTOMER_RECEIPT_ALLOCATION_REVERSED",
                ),
                entity_type="customer_receipt_allocation_reversal",
                entity_id=reversal.id,
                payload=self._reversal_audit_payload(reversal),
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Allocation reversal conflicts with the current financial state",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        await self.session.refresh(reversal)
        return reversal
