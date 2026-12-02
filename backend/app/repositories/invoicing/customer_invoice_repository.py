from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import List, Tuple

from sqlalchemy import case, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.customer import Customer
from app.models.customer_invoice import CustomerInvoice, CustomerInvoiceStatus
from app.models.customer_receipt_allocation import CustomerReceiptAllocation
from app.models.customer_receipt_allocation_reversal import CustomerReceiptAllocationReversal


class CustomerInvoiceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get(self, organization_id: str, invoice_id: str) -> CustomerInvoice | None:
        return await self.session.scalar(
            select(CustomerInvoice).where(
                CustomerInvoice.organization_id == organization_id,
                CustomerInvoice.id == invoice_id,
            )
        )

    async def get_for_update(self, organization_id: str, invoice_id: str) -> CustomerInvoice | None:
        return await self.session.scalar(
            select(CustomerInvoice)
            .where(
                CustomerInvoice.organization_id == organization_id,
                CustomerInvoice.id == invoice_id,
            )
            .with_for_update()
        )

    async def list(
        self,
        organization_id: str,
        *,
        skip: int,
        limit: int,
        customer_id: str | None = None,
        status: CustomerInvoiceStatus | None = None,
        due_before: date | None = None,
    ) -> List[CustomerInvoice]:
        statement = select(CustomerInvoice).where(CustomerInvoice.organization_id == organization_id)
        if customer_id is not None:
            statement = statement.where(CustomerInvoice.customer_id == customer_id)
        if status is not None:
            statement = statement.where(CustomerInvoice.status == status)
        if due_before is not None:
            statement = statement.where(CustomerInvoice.due_date <= due_before)
        result = await self.session.scalars(
            statement.order_by(CustomerInvoice.invoice_date.desc(), CustomerInvoice.invoice_number, CustomerInvoice.id)
            .offset(skip)
            .limit(limit)
        )
        return list(result.all())

    async def sum_allocated_for_invoice(self, organization_id: str, invoice_id: str) -> Decimal:
        reversal_exists = (
            select(CustomerReceiptAllocationReversal.id)
            .where(
                CustomerReceiptAllocationReversal.organization_id == CustomerReceiptAllocation.organization_id,
                CustomerReceiptAllocationReversal.allocation_id == CustomerReceiptAllocation.id,
            )
            .exists()
        )
        value = await self.session.scalar(
            select(func.coalesce(func.sum(CustomerReceiptAllocation.amount), 0)).where(
                CustomerReceiptAllocation.organization_id == organization_id,
                CustomerReceiptAllocation.invoice_id == invoice_id,
                ~reversal_exists,
            )
        )
        return Decimal(value or 0)

    async def list_with_allocated(
        self,
        organization_id: str,
        *,
        skip: int,
        limit: int,
        customer_id: str | None = None,
        status: CustomerInvoiceStatus | None = None,
        due_before: date | None = None,
    ) -> List[Tuple[CustomerInvoice, Decimal]]:
        reversal_exists = (
            select(CustomerReceiptAllocationReversal.id)
            .where(
                CustomerReceiptAllocationReversal.organization_id == CustomerReceiptAllocation.organization_id,
                CustomerReceiptAllocationReversal.allocation_id == CustomerReceiptAllocation.id,
            )
            .exists()
        )
        allocated = (
            select(func.coalesce(func.sum(CustomerReceiptAllocation.amount), 0))
            .where(
                CustomerReceiptAllocation.organization_id == CustomerInvoice.organization_id,
                CustomerReceiptAllocation.invoice_id == CustomerInvoice.id,
                ~reversal_exists,
            )
            .correlate(CustomerInvoice)
            .scalar_subquery()
        )
        statement = select(CustomerInvoice, allocated.label("allocated_amount")).where(
            CustomerInvoice.organization_id == organization_id
        )
        if customer_id is not None:
            statement = statement.where(CustomerInvoice.customer_id == customer_id)
        if status is not None:
            statement = statement.where(CustomerInvoice.status == status)
        if due_before is not None:
            statement = statement.where(CustomerInvoice.due_date <= due_before)
        rows = (
            await self.session.execute(
                statement.order_by(
                    CustomerInvoice.invoice_date.desc(),
                    CustomerInvoice.invoice_number,
                    CustomerInvoice.id,
                )
                .offset(skip)
                .limit(limit)
            )
        ).all()
        return [(row[0], Decimal(row[1] or 0)) for row in rows]

    async def list_issued_for_exposure(
        self, organization_id: str
    ) -> List[Tuple[CustomerInvoice, Decimal]]:
        reversal_exists = (
            select(CustomerReceiptAllocationReversal.id)
            .where(
                CustomerReceiptAllocationReversal.organization_id == CustomerReceiptAllocation.organization_id,
                CustomerReceiptAllocationReversal.allocation_id == CustomerReceiptAllocation.id,
            )
            .exists()
        )
        allocated = (
            select(func.coalesce(func.sum(CustomerReceiptAllocation.amount), 0))
            .where(
                CustomerReceiptAllocation.organization_id == CustomerInvoice.organization_id,
                CustomerReceiptAllocation.invoice_id == CustomerInvoice.id,
                ~reversal_exists,
            )
            .correlate(CustomerInvoice)
            .scalar_subquery()
        )
        rows = (
            await self.session.execute(
                select(CustomerInvoice, allocated.label("allocated_amount"))
                .options(selectinload(CustomerInvoice.customer))
                .where(
                    CustomerInvoice.organization_id == organization_id,
                    CustomerInvoice.status == CustomerInvoiceStatus.ISSUED,
                )
                .order_by(
                    CustomerInvoice.customer_id,
                    CustomerInvoice.currency_code,
                    CustomerInvoice.due_date,
                    CustomerInvoice.id,
                )
            )
        ).all()
        return [(row[0], Decimal(row[1] or 0)) for row in rows]

    async def aggregate_issued_exposure_aging(
        self, organization_id: str, as_of_date: date
    ) -> List[dict]:
        """Aggregate issued invoice exposure in PostgreSQL, bounded by customer/currency."""
        reversal_exists = (
            select(CustomerReceiptAllocationReversal.id)
            .where(
                CustomerReceiptAllocationReversal.organization_id == CustomerReceiptAllocation.organization_id,
                CustomerReceiptAllocationReversal.allocation_id == CustomerReceiptAllocation.id,
            )
            .exists()
        )
        active_allocations = (
            select(
                CustomerReceiptAllocation.organization_id.label("organization_id"),
                CustomerReceiptAllocation.invoice_id.label("invoice_id"),
                func.sum(CustomerReceiptAllocation.amount).label("allocated_amount"),
            )
            .where(
                CustomerReceiptAllocation.organization_id == organization_id,
                ~reversal_exists,
            )
            .group_by(
                CustomerReceiptAllocation.organization_id,
                CustomerReceiptAllocation.invoice_id,
            )
            .subquery()
        )
        allocated = func.coalesce(active_allocations.c.allocated_amount, literal(0))
        outstanding = CustomerInvoice.total_amount - allocated
        overdue_days_30 = as_of_date - timedelta(days=30)
        overdue_days_60 = as_of_date - timedelta(days=60)
        overdue_days_90 = as_of_date - timedelta(days=90)

        def bucket(condition):
            return func.coalesce(
                func.sum(case((condition, outstanding), else_=literal(0))),
                literal(0),
            )

        rows = (
            await self.session.execute(
                select(
                    CustomerInvoice.customer_id.label("customer_id"),
                    Customer.legal_name.label("customer_name"),
                    CustomerInvoice.currency_code.label("currency_code"),
                    bucket(CustomerInvoice.due_date >= as_of_date).label("current_amount"),
                    bucket(
                        (CustomerInvoice.due_date < as_of_date)
                        & (CustomerInvoice.due_date >= overdue_days_30)
                    ).label("overdue_1_30_amount"),
                    bucket(
                        (CustomerInvoice.due_date < overdue_days_30)
                        & (CustomerInvoice.due_date >= overdue_days_60)
                    ).label("overdue_31_60_amount"),
                    bucket(
                        (CustomerInvoice.due_date < overdue_days_60)
                        & (CustomerInvoice.due_date >= overdue_days_90)
                    ).label("overdue_61_90_amount"),
                    bucket(CustomerInvoice.due_date < overdue_days_90).label("overdue_90_plus_amount"),
                    func.sum(case((allocated > CustomerInvoice.total_amount, 1), else_=0)).label(
                        "overallocated_invoice_count"
                    ),
                )
                .join(
                    Customer,
                    (Customer.organization_id == CustomerInvoice.organization_id)
                    & (Customer.id == CustomerInvoice.customer_id),
                )
                .outerjoin(
                    active_allocations,
                    (active_allocations.c.organization_id == CustomerInvoice.organization_id)
                    & (active_allocations.c.invoice_id == CustomerInvoice.id),
                )
                .where(
                    CustomerInvoice.organization_id == organization_id,
                    CustomerInvoice.status == CustomerInvoiceStatus.ISSUED,
                    outstanding != 0,
                )
                .group_by(
                    CustomerInvoice.customer_id,
                    Customer.legal_name,
                    CustomerInvoice.currency_code,
                )
                .order_by(CustomerInvoice.customer_id, CustomerInvoice.currency_code)
            )
        ).mappings().all()
        return [dict(row) for row in rows]

    def add(self, invoice: CustomerInvoice) -> None:
        self.session.add(invoice)
