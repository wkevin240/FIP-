from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from app.db.base import Base


class SupplierPaymentBankReconciliationLedgerLink(Base):
    """Append-only provenance link from a confirmed supplier debit match to a posted entry."""

    __tablename__ = "supplier_payment_bank_reconciliation_ledger_links"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "id",
            name="uq_supplier_payment_bank_rec_ledger_links_org_id",
        ),
        UniqueConstraint(
            "organization_id",
            "reconciliation_event_id",
            "id",
            name="uq_supplier_payment_bank_rec_ledger_links_org_event_id",
        ),
        UniqueConstraint(
            "organization_id",
            "reconciliation_event_id",
            "link_sequence",
            name="uq_supplier_payment_bank_rec_ledger_links_org_event_sequence",
        ),
        UniqueConstraint(
            "organization_id",
            "journal_entry_id",
            name="uq_supplier_payment_bank_rec_ledger_links_org_journal_entry",
        ),
        UniqueConstraint(
            "organization_id",
            "reconciliation_event_id",
            "actor_id",
            "idempotency_key",
            name="uq_supplier_payment_bank_rec_ledger_links_idempotency",
        ),
        ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_supplier_payment_bank_rec_ledger_links_organization",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "reconciliation_event_id"],
            [
                "supplier_payment_bank_reconciliation_events.organization_id",
                "supplier_payment_bank_reconciliation_events.id",
            ],
            name="fk_supplier_payment_bank_rec_ledger_links_org_event",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "journal_entry_id"],
            ["journal_entries.organization_id", "journal_entries.id"],
            name="fk_supplier_payment_bank_rec_ledger_links_org_journal_entry",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "reconciliation_event_id", "previous_link_id"],
            [
                "supplier_payment_bank_reconciliation_ledger_links.organization_id",
                "supplier_payment_bank_reconciliation_ledger_links.reconciliation_event_id",
                "supplier_payment_bank_reconciliation_ledger_links.id",
            ],
            name="fk_supplier_payment_bank_rec_ledger_links_previous",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_supplier_payment_bank_rec_ledger_links_actor",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "link_sequence > 0",
            name="ck_supplier_payment_bank_rec_ledger_links_sequence_positive",
        ),
        CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_supplier_payment_bank_rec_ledger_links_idempotency_not_blank",
        ),
        CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_supplier_payment_bank_rec_ledger_links_request_hash_sha256",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "evidence_json IS NOT NULL AND jsonb_typeof(evidence_json::jsonb) = 'object'",
            name="ck_supplier_payment_bank_rec_ledger_links_evidence_object",
        ).ddl_if(dialect="postgresql"),
        Index(
            "ix_supplier_payment_bank_rec_ledger_links_org_event_sequence",
            "organization_id",
            "reconciliation_event_id",
            "link_sequence",
        ),
    )

    organization_id = Column(String, nullable=False)
    reconciliation_event_id = Column(String, nullable=False)
    journal_entry_id = Column(String, nullable=False)
    link_sequence = Column(Integer, nullable=False)
    previous_link_id = Column(String, nullable=True)
    actor_id = Column(String, nullable=False)
    idempotency_key = Column(String(255), nullable=False)
    request_hash = Column(String(64), nullable=False)
    linked_at = Column(DateTime(timezone=True), nullable=False)
    evidence_json = Column(Text, nullable=False)
