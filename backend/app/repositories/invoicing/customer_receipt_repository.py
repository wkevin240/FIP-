from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.customer_invoice import CustomerInvoice
from app.models.customer_receipt import CustomerReceipt
from app.models.customer_receipt_allocation import CustomerReceiptAllocation


class CustomerReceiptRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_receipt(self, organization_id: str, receipt_id: str) -> CustomerReceipt | None:
        return await self.session.scalar(
            select(CustomerReceipt).where(
                CustomerReceipt.organization_id == organization_id,
                CustomerReceipt.id == receipt_id,
            )
        )

    async def get_receipt_for_update(self, organization_id: str, receipt_id: str) -> CustomerReceipt | None:
        return await self.session.scalar(
            select(CustomerReceipt)
            .where(
                CustomerReceipt.organization_id == organization_id,
                CustomerReceipt.id == receipt_id,
            )
            .with_for_update()
        )

    async def get_invoice_for_update(self, organization_id: str, invoice_id: str) -> CustomerInvoice | None:
        return await self.session.scalar(
            select(CustomerInvoice)
            .where(
                CustomerInvoice.organization_id == organization_id,
                CustomerInvoice.id == invoice_id,
            )
            .with_for_update()
        )

    async def get_allocation_by_key(
        self,
        organization_id: str,
        idempotency_key: str,
    ) -> CustomerReceiptAllocation | None:
        return await self.session.scalar(
            select(CustomerReceiptAllocation).where(
                CustomerReceiptAllocation.organization_id == organization_id,
                CustomerReceiptAllocation.idempotency_key == idempotency_key,
            )
        )

    async def sum_allocated_for_receipt(self, organization_id: str, receipt_id: str) -> Decimal:
        value = await self.session.scalar(
            select(func.coalesce(func.sum(CustomerReceiptAllocation.amount), 0)).where(
                CustomerReceiptAllocation.organization_id == organization_id,
                CustomerReceiptAllocation.receipt_id == receipt_id,
            )
        )
        return Decimal(value or 0)

    async def sum_allocated_for_invoice(self, organization_id: str, invoice_id: str) -> Decimal:
        value = await self.session.scalar(
            select(func.coalesce(func.sum(CustomerReceiptAllocation.amount), 0)).where(
                CustomerReceiptAllocation.organization_id == organization_id,
                CustomerReceiptAllocation.invoice_id == invoice_id,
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
    ) -> list[tuple[CustomerReceipt, Decimal]]:
        allocated = (
            select(func.coalesce(func.sum(CustomerReceiptAllocation.amount), 0))
            .where(
                CustomerReceiptAllocation.organization_id == CustomerReceipt.organization_id,
                CustomerReceiptAllocation.receipt_id == CustomerReceipt.id,
            )
            .correlate(CustomerReceipt)
            .scalar_subquery()
        )
        statement = select(CustomerReceipt, allocated.label("allocated_amount")).where(
            CustomerReceipt.organization_id == organization_id
        )
        if customer_id is not None:
            statement = statement.where(CustomerReceipt.customer_id == customer_id)
        rows = (
            await self.session.execute(
                statement.order_by(
                    CustomerReceipt.receipt_date.desc(),
                    CustomerReceipt.receipt_number,
                    CustomerReceipt.id,
                )
                .offset(skip)
                .limit(limit)
            )
        ).all()
        return [(row[0], Decimal(row[1] or 0)) for row in rows]

    async def list_allocations_for_receipt(
        self,
        organization_id: str,
        receipt_id: str,
    ) -> list[CustomerReceiptAllocation]:
        result = await self.session.scalars(
            select(CustomerReceiptAllocation)
            .where(
                CustomerReceiptAllocation.organization_id == organization_id,
                CustomerReceiptAllocation.receipt_id == receipt_id,
            )
            .order_by(CustomerReceiptAllocation.allocated_at, CustomerReceiptAllocation.id)
        )
        return list(result.all())

    def add_receipt(self, receipt: CustomerReceipt) -> None:
        self.session.add(receipt)

    def add_allocation(self, allocation: CustomerReceiptAllocation) -> None:
        self.session.add(allocation)
