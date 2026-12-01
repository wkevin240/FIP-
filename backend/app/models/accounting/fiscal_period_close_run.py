from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)

from app.db.base import Base


class FiscalPeriodCloseRun(Base):
    """Immutable, tenant-scoped snapshot of one period-close checklist execution."""

    __tablename__ = "fiscal_period_close_runs"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "id",
            name="uq_fiscal_period_close_runs_organization_id",
        ),
        UniqueConstraint(
            "organization_id", "fiscal_period_id", "request_id",
            name="uq_fiscal_period_close_runs_request",
        ),
        UniqueConstraint(
            "organization_id", "fiscal_period_id", "sequence_number",
            name="uq_fiscal_period_close_runs_period_sequence",
        ),
        CheckConstraint(
            "sequence_number > 0",
            name="ck_fiscal_period_close_runs_sequence_positive",
        ),
        CheckConstraint(
            "source_revision IS NULL OR source_revision >= 0",
            name="ck_fiscal_period_close_runs_source_revision_nonnegative",
        ),
        CheckConstraint(
            "length(request_id) = 36",
            name="ck_fiscal_period_close_runs_request_id_length",
        ),
        CheckConstraint(
            "length(checklist_version) > 0",
            name="ck_fiscal_period_close_runs_checklist_version",
        ),
        CheckConstraint(
            "length(snapshot_sha256) = 64",
            name="ck_fiscal_period_close_runs_snapshot_hash_length",
        ),
        Index(
            "ix_fiscal_period_close_runs_org_period_created",
            "organization_id", "fiscal_period_id", "created_at",
        ),
    )

    organization_id = Column(
        String, ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False
    )
    fiscal_period_id = Column(
        String, ForeignKey("fiscal_periods.id", ondelete="RESTRICT"), nullable=False
    )
    request_id = Column(String(36), nullable=False)
    sequence_number = Column(Integer, nullable=False)
    source_revision = Column(BigInteger, nullable=True)
    checklist_version = Column(String(64), nullable=False)
    snapshot_json = Column(Text, nullable=False)
    snapshot_sha256 = Column(String(64), nullable=False)
    created_by_user_id = Column(
        String, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )


class FiscalPeriodCloseRunEvent(Base):
    """Append-only lifecycle event for a persisted period-close snapshot."""

    __tablename__ = "fiscal_period_close_run_events"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "close_run_id", "sequence_number",
            name="uq_fiscal_period_close_run_event_sequence",
        ),
        UniqueConstraint(
            "organization_id", "close_run_id", "request_id", "event_type",
            name="uq_fiscal_period_close_run_event_request",
        ),
        CheckConstraint(
            "sequence_number > 0",
            name="ck_fiscal_period_close_run_event_sequence_positive",
        ),
        CheckConstraint(
            "event_type IN ('CREATED', 'APPROVED', 'REJECTED', 'STALE', 'CLOSED')",
            name="ck_fiscal_period_close_run_event_type",
        ),
        CheckConstraint(
            "length(request_id) = 36",
            name="ck_fiscal_period_close_run_event_request_id_length",
        ),
        CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_fiscal_period_close_run_event_reason_not_blank",
        ),
        ForeignKeyConstraint(
            ["organization_id", "close_run_id"],
            [
                "fiscal_period_close_runs.organization_id",
                "fiscal_period_close_runs.id",
            ],
            name="fk_fiscal_period_close_run_event_run",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_fiscal_period_close_run_events_org_run_sequence",
            "organization_id", "close_run_id", "sequence_number",
        ),
    )

    organization_id = Column(String, nullable=False)
    close_run_id = Column(String, nullable=False)
    sequence_number = Column(Integer, nullable=False)
    request_id = Column(String(36), nullable=False)
    event_type = Column(String(16), nullable=False)
    reason = Column(Text, nullable=False)
    actor_id = Column(
        String, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    acknowledge_review_items = Column(
        Boolean, nullable=False, default=False, server_default=false()
    )
