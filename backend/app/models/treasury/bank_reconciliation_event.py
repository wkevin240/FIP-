from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from app.db.base import Base


class BankReconciliationEvent(Base):
    """Append-only event in one bank-transaction reconciliation history."""

    __tablename__ = "bank_reconciliation_events"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "id",
            name="uq_bank_reconciliation_events_org_id",
        ),
        UniqueConstraint(
            "organization_id",
            "bank_transaction_id",
            "id",
            name="uq_bank_reconciliation_events_org_transaction_id",
        ),
        UniqueConstraint(
            "organization_id",
            "bank_transaction_id",
            "event_sequence",
            name="uq_bank_reconciliation_events_org_transaction_sequence",
        ),
        UniqueConstraint(
            "organization_id",
            "bank_transaction_id",
            "actor_id",
            "idempotency_key",
            name="uq_bank_reconciliation_events_idempotency",
        ),
        ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_bank_reconciliation_events_organization",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "bank_transaction_id"],
            ["bank_transactions.organization_id", "bank_transactions.id"],
            name="fk_bank_reconciliation_events_bank_transaction",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "receipt_id"],
            ["customer_receipts.organization_id", "customer_receipts.id"],
            name="fk_bank_reconciliation_events_customer_receipt",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "bank_transaction_id", "previous_event_id"],
            [
                "bank_reconciliation_events.organization_id",
                "bank_reconciliation_events.bank_transaction_id",
                "bank_reconciliation_events.id",
            ],
            name="fk_bank_reconciliation_events_previous_event",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_bank_reconciliation_events_organization",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_bank_reconciliation_events_actor",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "event_sequence > 0",
            name="ck_bank_reconciliation_events_sequence_positive",
        ),
        CheckConstraint(
            "event_type IN ('PROPOSED', 'CONFIRMED', 'REJECTED', 'REVERSED')",
            name="ck_bank_reconciliation_events_type",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_bank_reconciliation_events_idempotency_not_blank",
        ),
        CheckConstraint(
            "(event_type = 'PROPOSED' AND matching_basis IN ('REFERENCE_AMOUNT_DATE', 'AMOUNT_DATE') "
            "AND evidence_json IS NOT NULL) OR "
            "(event_type <> 'PROPOSED' AND matching_basis IS NULL AND evidence_json IS NULL)",
            name="ck_bank_reconciliation_events_proposal_evidence",
        ),
        CheckConstraint(
            "(event_type IN ('REJECTED', 'REVERSED') AND reason IS NOT NULL AND length(trim(reason)) > 0) "
            "OR (event_type IN ('PROPOSED', 'CONFIRMED') AND reason IS NULL)",
            name="ck_bank_reconciliation_events_reason",
        ),
        CheckConstraint(
            "evidence_json IS NULL OR jsonb_typeof(evidence_json::jsonb) = 'object'",
            name="ck_bank_reconciliation_events_evidence_object",
        ).ddl_if(dialect="postgresql"),
        Index(
            "ix_bank_reconciliation_events_org_receipt_type",
            "organization_id",
            "receipt_id",
            "event_type",
            "event_sequence",
        ),
    )

    organization_id = Column(String, nullable=False)
    bank_transaction_id = Column(String, nullable=False)
    receipt_id = Column(String, nullable=False)
    event_sequence = Column(Integer, nullable=False)
    event_type = Column(String(16), nullable=False)
    previous_event_id = Column(String, nullable=True)
    actor_id = Column(String, nullable=False)
    idempotency_key = Column(String(255), nullable=False)
    occurred_at = Column(DateTime(timezone=True), nullable=False)
    reason = Column(String(500), nullable=True)
    matching_basis = Column(String(32), nullable=True)
    evidence_json = Column(Text, nullable=True)
