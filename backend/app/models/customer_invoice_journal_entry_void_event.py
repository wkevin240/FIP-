from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)

from app.db.base import Base


class CustomerInvoiceJournalEntryVoidEvent(Base):
    """Append-only maker-checker event for one immutable customer-invoice journal version."""

    __tablename__ = "customer_invoice_journal_entry_void_events"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "source_link_id",
            "sequence_number",
            name="uq_ar_invoice_journal_void_event_sequence",
        ),
        UniqueConstraint(
            "organization_id",
            "source_link_id",
            "request_id",
            "event_type",
            name="uq_ar_invoice_journal_void_event_request_type",
        ),
        ForeignKeyConstraint(
            ["organization_id", "source_link_id"],
            [
                "customer_invoice_journal_entries.organization_id",
                "customer_invoice_journal_entries.id",
            ],
            name="fk_ar_invoice_journal_void_event_source_link",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_ar_invoice_journal_void_event_actor",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "sequence_number > 0",
            name="ck_ar_invoice_journal_void_event_sequence_positive",
        ),
        CheckConstraint(
            "event_type IN ('VOID_REQUESTED', 'VOID_APPROVED', 'VOID_REJECTED')",
            name="ck_ar_invoice_journal_void_event_type",
        ),
        CheckConstraint(
            "length(btrim(request_id)) > 0",
            name="ck_ar_invoice_journal_void_event_request_not_blank",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "length(btrim(reason)) > 0",
            name="ck_ar_invoice_journal_void_event_reason_not_blank",
        ).ddl_if(dialect="postgresql"),
        Index(
            "ix_ar_invoice_journal_void_events_org_link_sequence",
            "organization_id",
            "source_link_id",
            "sequence_number",
        ),
    )

    organization_id = Column(String, nullable=False)
    source_link_id = Column(String, nullable=False)
    sequence_number = Column(Integer, nullable=False)
    request_id = Column(String(36), nullable=False)
    event_type = Column(String(16), nullable=False)
    reason = Column(String(1000), nullable=False)
    actor_id = Column(String, nullable=False)
