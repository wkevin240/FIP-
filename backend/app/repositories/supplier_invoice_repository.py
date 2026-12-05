from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.supplier import Supplier
from app.models.supplier_invoice import SupplierInvoice, SupplierInvoiceStatus
from app.models.supplier_payment import SupplierPayment, SupplierPaymentAllocation, SupplierPaymentReversal


class SupplierInvoiceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_id(self, organization_id: str, invoice_id: str) -> SupplierInvoice | None:
        return await self.session.scalar(
            select(SupplierInvoice).where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.id == invoice_id,
            )
        )

    async def get_for_update(self, organization_id: str, invoice_id: str) -> SupplierInvoice | None:
        return await self.session.scalar(
            select(SupplierInvoice)
            .where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.id == invoice_id,
            )
            .with_for_update()
        )

    async def get_by_number(self, organization_id: str, supplier_id: str, invoice_number: str) -> SupplierInvoice | None:
        return await self.session.scalar(
            select(SupplierInvoice).where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.supplier_id == supplier_id,
                SupplierInvoice.invoice_number == invoice_number,
            )
        )

    async def list(
        self,
        organization_id: str,
        skip: int = 0,
        limit: int = 100,
        status: str | None = None,
        supplier_id: str | None = None,
    ) -> list[SupplierInvoice]:
        statement = select(SupplierInvoice).where(SupplierInvoice.organization_id == organization_id)
        if status is not None:
            statement = statement.where(SupplierInvoice.status == status)
        if supplier_id is not None:
            statement = statement.where(SupplierInvoice.supplier_id == supplier_id)
        result = await self.session.scalars(
            statement.order_by(SupplierInvoice.invoice_date.desc(), SupplierInvoice.id).offset(skip).limit(limit)
        )
        return list(result.all())

    async def list_approved_for_exposure(self, organization_id: str) -> list[SupplierInvoice]:
        result = await self.session.scalars(
            select(SupplierInvoice)
            .options(selectinload(SupplierInvoice.supplier))
            .where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.status == SupplierInvoiceStatus.APPROVED,
            )
            .order_by(SupplierInvoice.supplier_id, SupplierInvoice.currency_code, SupplierInvoice.due_date, SupplierInvoice.id)
        )
        return list(result.all())

    def build_approved_exposure_aging_statement(self, organization_id: str, as_of_date: date):
        """Build the production AP Aging SELECT without executing it.

        Keeping construction separate allows safe SQL compilation and EXPLAIN
        capture while ensuring benchmarks inspect the same statement as the API.
        """
        allocation_rows = (
            select(
                SupplierPaymentAllocation.organization_id.label("organization_id"),
                SupplierPaymentAllocation.invoice_id.label("invoice_id"),
                func.sum(SupplierPaymentAllocation.amount).label("allocated_amount"),
                func.sum(
                    case(
                        (
                            (SupplierPayment.supplier_id != SupplierInvoice.supplier_id)
                            | (SupplierPayment.currency_code != SupplierInvoice.currency_code)
                            | (SupplierPaymentAllocation.supplier_id != SupplierInvoice.supplier_id),
                            1,
                        ),
                        else_=0,
                    )
                ).label("invalid_allocation_count"),
            )
            .join(
                SupplierPayment,
                and_(
                    SupplierPayment.organization_id == SupplierPaymentAllocation.organization_id,
                    SupplierPayment.id == SupplierPaymentAllocation.payment_id,
                ),
            )
            .join(
                SupplierInvoice,
                and_(
                    SupplierInvoice.organization_id == SupplierPaymentAllocation.organization_id,
                    SupplierInvoice.id == SupplierPaymentAllocation.invoice_id,
                ),
            )
            .outerjoin(
                SupplierPaymentReversal,
                and_(
                    SupplierPaymentReversal.organization_id == SupplierPayment.organization_id,
                    SupplierPaymentReversal.payment_id == SupplierPayment.id,
                ),
            )
            .where(
                SupplierPaymentAllocation.organization_id == organization_id,
                SupplierInvoice.status == SupplierInvoiceStatus.APPROVED,
                SupplierPaymentReversal.id.is_(None),
            )
            .group_by(SupplierPaymentAllocation.organization_id, SupplierPaymentAllocation.invoice_id)
            .subquery()
        )
        allocated = func.coalesce(allocation_rows.c.allocated_amount, literal(0))
        invalid_allocations = func.coalesce(allocation_rows.c.invalid_allocation_count, literal(0))
        outstanding = SupplierInvoice.total_amount - allocated
        day_30 = as_of_date - timedelta(days=30)
        day_60 = as_of_date - timedelta(days=60)
        day_90 = as_of_date - timedelta(days=90)

        def bucket(condition):
            return func.coalesce(func.sum(case((condition, outstanding), else_=literal(0))), literal(0))

        return (
            select(
                SupplierInvoice.supplier_id.label("supplier_id"),
                Supplier.legal_name.label("supplier_name"),
                SupplierInvoice.currency_code.label("currency_code"),
                bucket(SupplierInvoice.due_date >= as_of_date).label("current_amount"),
                bucket((SupplierInvoice.due_date < as_of_date) & (SupplierInvoice.due_date >= day_30)).label("overdue_1_30_amount"),
                bucket((SupplierInvoice.due_date < day_30) & (SupplierInvoice.due_date >= day_60)).label("overdue_31_60_amount"),
                bucket((SupplierInvoice.due_date < day_60) & (SupplierInvoice.due_date >= day_90)).label("overdue_61_90_amount"),
                bucket(SupplierInvoice.due_date < day_90).label("overdue_90_plus_amount"),
                func.sum(
                    case(
                        ((allocated > SupplierInvoice.total_amount) | (invalid_allocations > 0), 1),
                        else_=0,
                    )
                ).label("overallocated_invoice_count"),
            )
            .join(
                Supplier,
                (Supplier.organization_id == SupplierInvoice.organization_id)
                & (Supplier.id == SupplierInvoice.supplier_id),
            )
            .outerjoin(
                allocation_rows,
                (allocation_rows.c.organization_id == SupplierInvoice.organization_id)
                & (allocation_rows.c.invoice_id == SupplierInvoice.id),
            )
            .where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.status == SupplierInvoiceStatus.APPROVED,
                or_(
                    outstanding != 0,
                    invalid_allocations > 0,
                    allocated > SupplierInvoice.total_amount,
                ),
            )
            .group_by(SupplierInvoice.supplier_id, Supplier.legal_name, SupplierInvoice.currency_code)
            .order_by(SupplierInvoice.supplier_id, SupplierInvoice.currency_code)
        )

    async def aggregate_approved_exposure_aging(self, organization_id: str, as_of_date: date) -> list[dict]:
        """Execute the production AP Aging aggregate statement."""
        statement = self.build_approved_exposure_aging_statement(organization_id, as_of_date)
        rows = (await self.session.execute(statement)).mappings().all()
        return [dict(row) for row in rows]

    def add(self, invoice: SupplierInvoice) -> None:
        self.session.add(invoice)
