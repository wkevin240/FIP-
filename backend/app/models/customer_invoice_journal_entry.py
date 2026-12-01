from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.db.base import Base


class CustomerInvoiceJournalEntry(Base):
    """Immutable provenance from an issued customer invoice to its recognition journal."""

    __tablename__ = "customer_invoice_journal_entries"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "id",
            name="uq_customer_invoice_journal_entries_org_id",
        ),
        UniqueConstraint(
            "organization_id",
            "invoice_id",
            "version_number",
            name="uq_customer_invoice_journal_entries_org_invoice_version",
        ),
        CheckConstraint(
            "version_number > 0",
            name="ck_customer_invoice_journal_entries_version_positive",
        ),
        UniqueConstraint(
            "organization_id",
            "journal_entry_id",
            name="uq_customer_invoice_journal_entries_org_journal",
        ),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_customer_invoice_journal_entries_org_idempotency",
        ),
        CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name="ck_customer_invoice_journal_entries_idempotency_not_blank",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_customer_invoice_journal_entries_request_hash",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "receivable_account_id <> revenue_account_id AND "
            "(tax_account_id IS NULL OR tax_account_id NOT IN "
            "(receivable_account_id, revenue_account_id))",
            name="ck_customer_invoice_journal_entries_accounts_distinct",
        ),
        ForeignKeyConstraint(
            ["organization_id", "invoice_id"],
            ["customer_invoices.organization_id", "customer_invoices.id"],
            name="fk_customer_invoice_journal_entries_org_invoice",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "journal_entry_id"],
            ["journal_entries.organization_id", "journal_entries.id"],
            name="fk_customer_invoice_journal_entries_org_journal",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "receivable_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_customer_invoice_journal_entries_org_receivable_account",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "revenue_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_customer_invoice_journal_entries_org_revenue_account",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "tax_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_customer_invoice_journal_entries_org_tax_account",
            ondelete="RESTRICT",
        ),
    )

    organization_id = Column(
        String,
        ForeignKey(
            "organizations.id",
            name="fk_customer_invoice_journal_entries_organization",
            ondelete="RESTRICT",
        ),
        nullable=False,
        index=True,
    )
    invoice_id = Column(String, nullable=False, index=True)
    version_number = Column(Integer, nullable=False, default=1, server_default="1")
    journal_entry_id = Column(String, nullable=False, index=True)
    receivable_account_id = Column(String, nullable=False)
    revenue_account_id = Column(String, nullable=False)
    tax_account_id = Column(String, nullable=True)
    idempotency_key = Column(String(255), nullable=False)
    request_hash = Column(String(64), nullable=False)
    created_by = Column(
        String,
        ForeignKey(
            "users.id",
            name="fk_customer_invoice_journal_entries_creator",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )

    invoice = relationship("CustomerInvoice")
    journal_entry = relationship("JournalEntry", overlaps="invoice")
