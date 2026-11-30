from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import relationship

from app.db.base import Base


class SupplierInvoiceAccountingCoding(Base):
    """Tenant-scoped, manually selected accounting coding for an approved invoice."""

    __tablename__ = "supplier_invoice_accounting_codings"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "id",
            name="uq_supplier_invoice_accounting_codings_org_id",
        ),
        UniqueConstraint(
            "organization_id",
            "invoice_id",
            "version",
            name="uq_supplier_invoice_accounting_codings_invoice_version",
        ),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_supplier_invoice_accounting_codings_idempotency",
        ),
        CheckConstraint("version > 0", name="ck_supplier_invoice_accounting_codings_version_positive"),
        CheckConstraint(
            "subtotal_snapshot >= 0 AND tax_amount_snapshot >= 0 AND total_amount_snapshot > 0",
            name="ck_supplier_invoice_accounting_codings_amounts_non_negative",
        ),
        CheckConstraint(
            "total_amount_snapshot = subtotal_snapshot + tax_amount_snapshot",
            name="ck_supplier_invoice_accounting_codings_total_components",
        ),
        CheckConstraint(
            "(tax_amount_snapshot = 0 AND tax_component_account_id IS NULL) OR "
            "(tax_amount_snapshot > 0 AND tax_component_account_id IS NOT NULL)",
            name="ck_supplier_invoice_accounting_codings_tax_account_presence",
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'APPROVED', 'REJECTED')",
            name="ck_supplier_invoice_accounting_codings_status",
        ),
        CheckConstraint(
            "(status = 'DRAFT' AND decided_by IS NULL AND decided_at IS NULL AND decision_reason IS NULL) OR "
            "(status = 'APPROVED' AND decided_by IS NOT NULL AND decided_at IS NOT NULL) OR "
            "(status = 'REJECTED' AND decided_by IS NOT NULL AND decided_at IS NOT NULL "
            "AND decision_reason IS NOT NULL AND btrim(decision_reason) <> '')",
            name="ck_supplier_invoice_accounting_codings_decision_metadata",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name="ck_supplier_invoice_accounting_codings_idempotency_not_blank",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_supplier_invoice_accounting_codings_request_hash_sha256",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "currency_code_snapshot ~ '^[A-Z]{3}$'",
            name="ck_supplier_invoice_accounting_codings_currency_code",
        ).ddl_if(dialect="postgresql"),
        ForeignKeyConstraint(
            ["organization_id", "invoice_id"],
            ["supplier_invoices.organization_id", "supplier_invoices.id"],
            name="fk_supplier_invoice_accounting_codings_org_invoice",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "payable_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_supplier_invoice_accounting_codings_org_payable_account",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "tax_component_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_supplier_invoice_accounting_codings_org_tax_account",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_supplier_invoice_accounting_codings_org_invoice_version",
            "organization_id",
            "invoice_id",
            "version",
        ),
        Index(
            "uq_supplier_invoice_accounting_codings_active",
            "organization_id",
            "invoice_id",
            unique=True,
            postgresql_where=text("status IN ('DRAFT', 'APPROVED')"),
        ).ddl_if(dialect="postgresql"),
    )

    organization_id = Column(
        String, ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    invoice_id = Column(String, nullable=False, index=True)
    version = Column(Integer, nullable=False)
    currency_code_snapshot = Column(String(3), nullable=False)
    subtotal_snapshot = Column(Numeric(20, 2), nullable=False)
    tax_amount_snapshot = Column(Numeric(20, 2), nullable=False)
    total_amount_snapshot = Column(Numeric(20, 2), nullable=False)
    payable_account_id = Column(String, nullable=False)
    tax_component_account_id = Column(String, nullable=True)
    status = Column(String(16), nullable=False, default="DRAFT")
    idempotency_key = Column(String(128), nullable=False)
    request_hash = Column(String(64), nullable=False)
    created_by = Column(String, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    decided_by = Column(String, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decision_reason = Column(Text, nullable=True)

    invoice = relationship("SupplierInvoice")
    payable_account = relationship("Account", foreign_keys=[payable_account_id])
    tax_component_account = relationship("Account", foreign_keys=[tax_component_account_id])
    creator = relationship("User", foreign_keys=[created_by])
    decider = relationship("User", foreign_keys=[decided_by])
    lines = relationship(
        "SupplierInvoiceAccountingCodingLine",
        back_populates="coding",
        cascade="all, delete-orphan",
        order_by="SupplierInvoiceAccountingCodingLine.line_number",
    )


class SupplierInvoiceAccountingCodingLine(Base):
    """One manually classified debit allocation within a supplier-invoice coding."""

    __tablename__ = "supplier_invoice_accounting_coding_lines"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "coding_id",
            "line_number",
            name="uq_supplier_invoice_accounting_coding_lines_number",
        ),
        CheckConstraint("line_number > 0", name="ck_supplier_invoice_accounting_coding_lines_number_positive"),
        CheckConstraint("amount > 0", name="ck_supplier_invoice_accounting_coding_lines_amount_positive"),
        ForeignKeyConstraint(
            ["organization_id", "coding_id"],
            ["supplier_invoice_accounting_codings.organization_id", "supplier_invoice_accounting_codings.id"],
            name="fk_supplier_invoice_accounting_coding_lines_org_coding",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_supplier_invoice_accounting_coding_lines_org_account",
            ondelete="RESTRICT",
        ),
    )

    organization_id = Column(
        String, ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    coding_id = Column(String, nullable=False, index=True)
    line_number = Column(Integer, nullable=False)
    account_id = Column(String, nullable=False, index=True)
    amount = Column(Numeric(20, 2), nullable=False, default=Decimal("0.00"))
    description = Column(String(255), nullable=True)

    coding = relationship("SupplierInvoiceAccountingCoding", back_populates="lines")
    account = relationship("Account")
