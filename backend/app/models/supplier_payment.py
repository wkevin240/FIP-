from enum import Enum

from sqlalchemy import CheckConstraint, Column, Date, DateTime, ForeignKey, ForeignKeyConstraint, Index, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship

from app.db.base import Base


class SupplierPaymentMethod(str, Enum):
    BANK_TRANSFER = "BANK_TRANSFER"
    CASH = "CASH"
    CHEQUE = "CHEQUE"
    MOBILE_MONEY = "MOBILE_MONEY"
    OTHER = "OTHER"


class SupplierPayment(Base):
    """Immutable supplier payment record; accounting posting is a separate workflow."""

    __tablename__ = "supplier_payments"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_supplier_payment_organization_id_id"),
        UniqueConstraint("organization_id", "supplier_id", "payment_reference", name="uq_supplier_payment_org_supplier_reference"),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_supplier_payment_org_idempotency"),
        ForeignKeyConstraint(
            ["organization_id", "supplier_id"],
            ["suppliers.organization_id", "suppliers.id"],
            name="fk_supplier_payment_supplier_same_organization",
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount > 0", name="ck_supplier_payment_amount_positive"),
        CheckConstraint(
            "(supplier_code_snapshot IS NULL AND supplier_name_snapshot IS NULL) OR "
            "(supplier_code_snapshot IS NOT NULL AND length(trim(supplier_code_snapshot)) > 0 "
            "AND supplier_name_snapshot IS NOT NULL AND length(trim(supplier_name_snapshot)) > 0)",
            name="ck_supplier_payment_identity_snapshot_pair",
        ),
        CheckConstraint(
            "payment_method IN ('BANK_TRANSFER','CASH','CHEQUE','MOBILE_MONEY','OTHER')",
            name="ck_supplier_payment_method",
        ),
        CheckConstraint("btrim(payment_reference) <> ''", name="ck_supplier_payment_reference_not_blank").ddl_if(dialect="postgresql"),
        CheckConstraint("currency_code ~ '^[A-Z]{3}$'", name="ck_supplier_payment_currency_code_canonical").ddl_if(dialect="postgresql"),
        CheckConstraint("btrim(idempotency_key) <> ''", name="ck_supplier_payment_idempotency_not_blank").ddl_if(dialect="postgresql"),
        Index("ix_supplier_payments_organization_date", "organization_id", "payment_date"),
    )

    organization_id = Column(String, ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True)
    supplier_id = Column(String, nullable=False, index=True)
    supplier_code_snapshot = Column(String(50), nullable=True)
    supplier_name_snapshot = Column(String(255), nullable=True)
    payment_reference = Column(String(128), nullable=False)
    payment_date = Column(Date, nullable=False, index=True)
    currency_code = Column(String(3), nullable=False)
    amount = Column(Numeric(20, 2), nullable=False)
    payment_method = Column(String(32), nullable=False)
    notes = Column(Text, nullable=True)
    idempotency_key = Column(String(128), nullable=False)
    created_by = Column(String, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)

    organization = relationship("Organization")
    supplier = relationship("Supplier", viewonly=True)
    creator = relationship("User", foreign_keys=[created_by])
    allocations = relationship("SupplierPaymentAllocation", back_populates="payment")
    reversal = relationship("SupplierPaymentReversal", back_populates="payment", uselist=False)


class SupplierPaymentAllocation(Base):
    """Append-only application of one supplier payment to one approved invoice."""

    __tablename__ = "supplier_payment_allocations"
    __table_args__ = (
        UniqueConstraint("organization_id", "payment_id", "invoice_id", name="uq_supplier_payment_allocation_pair"),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_supplier_payment_allocation_org_idempotency"),
        ForeignKeyConstraint(
            ["organization_id", "payment_id"],
            ["supplier_payments.organization_id", "supplier_payments.id"],
            name="fk_supplier_payment_allocation_payment_same_organization",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "invoice_id"],
            ["supplier_invoices.organization_id", "supplier_invoices.id"],
            name="fk_supplier_payment_allocation_invoice_same_organization",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "supplier_id"],
            ["suppliers.organization_id", "suppliers.id"],
            name="fk_supplier_payment_allocation_supplier_same_organization",
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount > 0", name="ck_supplier_payment_allocation_amount_positive"),
        CheckConstraint("btrim(idempotency_key) <> ''", name="ck_supplier_payment_allocation_idempotency_not_blank").ddl_if(dialect="postgresql"),
        Index("ix_supplier_payment_allocations_organization_invoice", "organization_id", "invoice_id"),
        Index("ix_supplier_payment_allocations_organization_payment", "organization_id", "payment_id"),
    )

    organization_id = Column(String, ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True)
    payment_id = Column(String, nullable=False, index=True)
    invoice_id = Column(String, nullable=False, index=True)
    supplier_id = Column(String, nullable=False, index=True)
    amount = Column(Numeric(20, 2), nullable=False)
    idempotency_key = Column(String(128), nullable=False)
    created_by = Column(String, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)

    payment = relationship("SupplierPayment", back_populates="allocations")
    invoice = relationship("SupplierInvoice", viewonly=True)
    supplier = relationship("Supplier", viewonly=True)
    creator = relationship("User", foreign_keys=[created_by])


class SupplierPaymentReversal(Base):
    """Append-only reversal event; it never deletes or edits the original payment."""

    __tablename__ = "supplier_payment_reversals"
    __table_args__ = (
        UniqueConstraint("organization_id", "payment_id", name="uq_supplier_payment_reversal_payment"),
        UniqueConstraint("organization_id", "idempotency_key", name="uq_supplier_payment_reversal_org_idempotency"),
        CheckConstraint(
            "idempotency_key IS NULL OR btrim(idempotency_key) <> ''",
            name="ck_supplier_payment_reversal_idempotency_not_blank",
        ).ddl_if(dialect="postgresql"),
        ForeignKeyConstraint(
            ["organization_id", "payment_id"],
            ["supplier_payments.organization_id", "supplier_payments.id"],
            name="fk_supplier_payment_reversal_payment_same_organization",
            ondelete="RESTRICT",
        ),
        CheckConstraint("btrim(reason) <> ''", name="ck_supplier_payment_reversal_reason_not_blank").ddl_if(dialect="postgresql"),
    )

    organization_id = Column(String, ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True)
    payment_id = Column(String, nullable=False, index=True)
    idempotency_key = Column(String(128), nullable=True)
    reason = Column(String(500), nullable=False)
    reversed_by = Column(String, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    reversed_at = Column(DateTime(timezone=True), nullable=False)

    payment = relationship("SupplierPayment", back_populates="reversal")
    reverser = relationship("User", foreign_keys=[reversed_by])
