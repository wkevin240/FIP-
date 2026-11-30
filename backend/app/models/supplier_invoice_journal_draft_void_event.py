from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
)

from app.db.base import Base


class SupplierInvoiceJournalDraftVoidEvent(Base):
    """Append-only maker-checker lifecycle event for a supplier invoice journal draft."""

    __tablename__ = "supplier_invoice_journal_draft_void_events"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "draft_id",
            "sequence_number",
            name="uq_ap_invoice_journal_draft_void_event_sequence",
        ),
        UniqueConstraint(
            "organization_id",
            "draft_id",
            "request_id",
            "event_type",
            name="uq_ap_invoice_journal_draft_void_event_request_type",
        ),
        ForeignKeyConstraint(
            ["organization_id", "draft_id"],
            ["supplier_invoice_journal_drafts.organization_id", "supplier_invoice_journal_drafts.id"],
            name="fk_ap_invoice_journal_draft_void_event_draft",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_ap_invoice_journal_draft_void_event_actor",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "sequence_number > 0",
            name="ck_ap_invoice_journal_draft_void_event_sequence_positive",
        ),
        CheckConstraint(
            "event_type IN ('VOID_REQUESTED', 'VOID_APPROVED', 'VOID_REJECTED')",
            name="ck_ap_invoice_journal_draft_void_event_type",
        ),
        CheckConstraint(
            "length(btrim(request_id)) > 0",
            name="ck_ap_invoice_journal_draft_void_event_request_not_blank",
        ),
        CheckConstraint(
            "length(btrim(reason)) > 0",
            name="ck_ap_invoice_journal_draft_void_event_reason_not_blank",
        ),
        Index(
            "ix_ap_invoice_journal_draft_void_events_org_draft_sequence",
            "organization_id",
            "draft_id",
            "sequence_number",
        ),
    )

    organization_id = Column(String, nullable=False)
    draft_id = Column(String, nullable=False)
    sequence_number = Column(Integer, nullable=False)
    request_id = Column(String(36), nullable=False)
    event_type = Column(String(16), nullable=False)
    reason = Column(String(1000), nullable=False)
    actor_id = Column(String, ForeignKey(
        "users.id",
        name="fk_ap_invoice_journal_draft_void_event_actor_single",
        ondelete="RESTRICT",
    ), nullable=False)
