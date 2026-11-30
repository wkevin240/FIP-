from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.db.base import Base


class SupplierInvoiceJournalDraft(Base):
    """Immutable provenance link from an approved invoice coding to a DRAFT journal."""

    __tablename__ = "supplier_invoice_journal_drafts"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "id",
            name="uq_supplier_invoice_journal_drafts_org_id",
        ),
        UniqueConstraint(
            "organization_id",
            "invoice_id",
            name="uq_supplier_invoice_journal_drafts_org_invoice",
        ),
        UniqueConstraint(
            "organization_id",
            "coding_id",
            name="uq_supplier_invoice_journal_drafts_org_coding",
        ),
        UniqueConstraint(
            "organization_id",
            "journal_entry_id",
            name="uq_supplier_invoice_journal_drafts_org_journal",
        ),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_supplier_invoice_journal_drafts_org_idempotency",
        ),
        CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name="ck_supplier_invoice_journal_drafts_idempotency_not_blank",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_supplier_invoice_journal_drafts_request_hash",
        ).ddl_if(dialect="postgresql"),
        ForeignKeyConstraint(
            ["organization_id", "invoice_id"],
            ["supplier_invoices.organization_id", "supplier_invoices.id"],
            name="fk_supplier_invoice_journal_drafts_org_invoice",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "coding_id"],
            ["supplier_invoice_accounting_codings.organization_id", "supplier_invoice_accounting_codings.id"],
            name="fk_supplier_invoice_journal_drafts_org_coding",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "journal_entry_id"],
            ["journal_entries.organization_id", "journal_entries.id"],
            name="fk_supplier_invoice_journal_drafts_org_journal",
            ondelete="RESTRICT",
        ),
    )

    organization_id = Column(
        String, ForeignKey(
            "organizations.id",
            name="fk_supplier_invoice_journal_drafts_organization",
            ondelete="RESTRICT",
        ), nullable=False, index=True
    )
    invoice_id = Column(String, nullable=False, index=True)
    coding_id = Column(String, nullable=False, index=True)
    journal_entry_id = Column(String, nullable=False, index=True)
    idempotency_key = Column(String(128), nullable=False)
    request_hash = Column(String(64), nullable=False)
    created_by = Column(String, ForeignKey(
        "users.id",
        name="fk_supplier_invoice_journal_drafts_creator",
        ondelete="RESTRICT",
    ), nullable=False)

    journal_entry = relationship("JournalEntry")
