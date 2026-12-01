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


class JournalEntryReversalEvent(Base):
    """Append-only maker-checker event stream for a posted journal reversal."""

    __tablename__ = "journal_entry_reversal_events"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "journal_entry_id",
            "sequence_number",
            name="uq_journal_reversal_event_sequence",
        ),
        UniqueConstraint(
            "organization_id",
            "journal_entry_id",
            "request_id",
            "event_type",
            name="uq_journal_reversal_event_request_type",
        ),
        ForeignKeyConstraint(
            ["organization_id", "journal_entry_id"],
            ["journal_entries.organization_id", "journal_entries.id"],
            name="fk_journal_reversal_event_source",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_journal_reversal_event_actor",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "sequence_number > 0",
            name="ck_journal_reversal_event_sequence_positive",
        ),
        CheckConstraint(
            "event_type IN ('REVERSAL_REQUESTED', 'REVERSAL_APPROVED', 'REVERSAL_REJECTED')",
            name="ck_journal_reversal_event_type",
        ),
        CheckConstraint(
            "length(btrim(request_id)) > 0",
            name="ck_journal_reversal_event_request_not_blank",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "length(btrim(reason)) > 0",
            name="ck_journal_reversal_event_reason_not_blank",
        ).ddl_if(dialect="postgresql"),
        Index(
            "ix_journal_reversal_events_org_journal_sequence",
            "organization_id",
            "journal_entry_id",
            "sequence_number",
        ),
    )

    organization_id = Column(String, nullable=False)
    journal_entry_id = Column(String, nullable=False)
    sequence_number = Column(Integer, nullable=False)
    request_id = Column(String(36), nullable=False)
    event_type = Column(String(24), nullable=False)
    reason = Column(String(1000), nullable=False)
    actor_id = Column(String, nullable=False)
