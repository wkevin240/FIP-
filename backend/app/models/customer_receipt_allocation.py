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


class CustomerReceiptAllocation(Base):
    """Immutable application of one customer receipt to one issued invoice."""

    __tablename__ = "customer_receipt_allocations"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "id",
            name="uq_customer_receipt_allocations_organization_id",
        ),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_customer_receipt_allocations_org_idempotency",
        ),
        ForeignKeyConstraint(
            ["organization_id", "receipt_id", "customer_id"],
            [
                "customer_receipts.organization_id",
                "customer_receipts.id",
                "customer_receipts.customer_id",
            ],
            name="fk_customer_receipt_allocations_receipt_customer",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "invoice_id", "customer_id"],
            [
                "customer_invoices.organization_id",
                "customer_invoices.id",
                "customer_invoices.customer_id",
            ],
            name="fk_customer_receipt_allocations_invoice_customer",
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount > 0", name="ck_customer_receipt_allocations_amount_positive"),
        CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name="ck_customer_receipt_allocations_idempotency_key_not_blank",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "idempotency_hash ~ '^[0-9a-f]{64}$'",
            name="ck_customer_receipt_allocations_idempotency_hash_sha256",
        ).ddl_if(dialect="postgresql"),
        Index("ix_customer_receipt_allocations_org_receipt", "organization_id", "receipt_id"),
        Index("ix_customer_receipt_allocations_org_invoice", "organization_id", "invoice_id"),
    )

    organization_id = Column(String, nullable=False)
    receipt_id = Column(String, nullable=False)
    invoice_id = Column(String, nullable=False)
    customer_id = Column(String, nullable=False)
    amount = Column(Numeric(20, 2), nullable=False)
    idempotency_key = Column(String(255), nullable=False)
    idempotency_hash = Column(String(64), nullable=False)
    allocated_by = Column(String, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    allocated_at = Column(DateTime(timezone=True), nullable=False)
