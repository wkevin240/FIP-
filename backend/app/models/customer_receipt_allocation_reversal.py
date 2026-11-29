from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
)

from app.db.base import Base


class CustomerReceiptAllocationReversal(Base):
    """Append-only full reversal of one customer receipt allocation."""

    __tablename__ = "customer_receipt_allocation_reversals"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "allocation_id",
            name="uq_customer_receipt_allocation_reversals_org_allocation",
        ),
        ForeignKeyConstraint(
            ["organization_id", "allocation_id"],
            ["customer_receipt_allocations.organization_id", "customer_receipt_allocations.id"],
            name="fk_customer_receipt_allocation_reversals_allocation",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "receipt_id", "customer_id"],
            ["customer_receipts.organization_id", "customer_receipts.id", "customer_receipts.customer_id"],
            name="fk_customer_receipt_allocation_reversals_receipt_customer",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "invoice_id", "customer_id"],
            ["customer_invoices.organization_id", "customer_invoices.id", "customer_invoices.customer_id"],
            name="fk_customer_receipt_allocation_reversals_invoice_customer",
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount > 0", name="ck_customer_receipt_allocation_reversals_amount_positive"),
        CheckConstraint(
            "btrim(reason) <> ''",
            name="ck_customer_receipt_allocation_reversals_reason_not_blank",
        ).ddl_if(dialect="postgresql"),
        Index("ix_customer_receipt_allocation_reversals_org_receipt", "organization_id", "receipt_id"),
        Index("ix_customer_receipt_allocation_reversals_org_invoice", "organization_id", "invoice_id"),
    )

    organization_id = Column(String, nullable=False)
    allocation_id = Column(String, nullable=False)
    receipt_id = Column(String, nullable=False)
    invoice_id = Column(String, nullable=False)
    customer_id = Column(String, nullable=False)
    amount = Column(Numeric(20, 2), nullable=False)
    reason = Column(String(500), nullable=False)
    reversed_by = Column(
        String,
        ForeignKey(
            "users.id",
            ondelete="RESTRICT",
            name="fk_customer_receipt_allocation_reversals_reversed_by",
        ),
        nullable=False,
    )
    reversed_at = Column(DateTime(timezone=True), nullable=False)
