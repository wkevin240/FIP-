from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
)

from app.db.base import Base


class BankTransaction(Base):
    """Immutable bank movement imported from a retained statement batch."""

    __tablename__ = "bank_transactions"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_bank_transactions_org_id"),
        UniqueConstraint(
            "organization_id",
            "treasury_bank_account_id",
            "external_id",
            name="uq_bank_transactions_org_account_external",
        ),
        ForeignKeyConstraint(
            ["organization_id", "treasury_bank_account_id"],
            ["treasury_bank_accounts.organization_id", "treasury_bank_accounts.id"],
            name="fk_bank_transactions_org_bank_account",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "source_import_id"],
            ["bank_statement_imports.organization_id", "bank_statement_imports.id"],
            name="fk_bank_transactions_org_source_import",
            ondelete="RESTRICT",
        ),
        CheckConstraint("amount <> 0", name="ck_bank_transactions_non_zero_amount"),
        CheckConstraint(
            "running_balance IS NULL OR running_balance <> 'NaN'::numeric",
            name="ck_bank_transactions_running_balance_finite",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "btrim(external_id) <> ''",
            name="ck_bank_transactions_external_id_not_blank",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "btrim(description) <> ''",
            name="ck_bank_transactions_description_not_blank",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "row_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bank_transactions_row_hash_sha256",
        ).ddl_if(dialect="postgresql"),
        Index(
            "ix_bank_transactions_org_account_date",
            "organization_id",
            "treasury_bank_account_id",
            "transaction_date",
        ),
    )

    organization_id = Column(
        String,
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    treasury_bank_account_id = Column(String, nullable=False)
    source_import_id = Column(String, nullable=False)
    transaction_date = Column(Date, nullable=False)
    value_date = Column(Date, nullable=True)
    amount = Column(Numeric(20, 2), nullable=False)
    running_balance = Column(Numeric(20, 2), nullable=True)
    description = Column(String(500), nullable=False)
    reference = Column(String(100), nullable=True)
    external_id = Column(String(100), nullable=False)
    row_hash = Column(String(64), nullable=False)
