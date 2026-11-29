from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
)

from sqlalchemy.orm import deferred

from app.db.base import Base


class BankStatementImport(Base):
    """Immutable, idempotent record of one normalized bank statement import."""

    __tablename__ = "bank_statement_imports"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_bank_statement_imports_org_id"),
        UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_bank_statement_imports_org_idempotency",
        ),
        ForeignKeyConstraint(
            ["organization_id", "treasury_bank_account_id"],
            ["treasury_bank_accounts.organization_id", "treasury_bank_accounts.id"],
            name="fk_bank_statement_imports_org_account",
            ondelete="RESTRICT",
        ),
        CheckConstraint("row_count > 0", name="ck_bank_statement_imports_positive_rows"),
        CheckConstraint(
            "imported_count >= 0 AND duplicate_count >= 0",
            name="ck_bank_statement_imports_non_negative_counts",
        ),
        CheckConstraint(
            "imported_count + duplicate_count = row_count",
            name="ck_bank_statement_imports_count_reconciliation",
        ),
        CheckConstraint(
            "status = 'COMPLETED'",
            name="ck_bank_statement_imports_completed_only",
        ),
        CheckConstraint(
            "format_version IN ('CSV_V1', 'CSV_V2')",
            name="ck_bank_statement_imports_format_version",
        ),
        CheckConstraint(
            "(format_version = 'CSV_V1' AND opening_balance IS NULL AND closing_balance IS NULL) "
            "OR (format_version = 'CSV_V2' AND opening_balance IS NOT NULL AND closing_balance IS NOT NULL)",
            name="ck_bank_statement_imports_balance_contract",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "(opening_balance IS NULL OR opening_balance <> 'NaN'::numeric) "
            "AND (closing_balance IS NULL OR closing_balance <> 'NaN'::numeric)",
            name="ck_bank_statement_imports_balances_finite",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "content_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bank_statement_imports_content_hash_sha256",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "(source_content IS NULL AND source_size_bytes IS NULL) OR "
            "(source_content IS NOT NULL AND source_size_bytes = octet_length(source_content) "
            "AND source_size_bytes > 0 AND source_size_bytes <= 5242880)",
            name="ck_bank_statement_imports_source_evidence_integrity",
        ).ddl_if(dialect="postgresql"),
        Index(
            "ix_bank_statement_imports_org_account_created",
            "organization_id",
            "treasury_bank_account_id",
            "created_at",
        ),
    )

    organization_id = Column(
        String,
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    treasury_bank_account_id = Column(String, nullable=False)
    imported_by_user_id = Column(
        String,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    idempotency_key = Column(String(255), nullable=False)
    content_hash = Column(String(64), nullable=False)
    source_filename = Column(String(255), nullable=False)
    source_content = deferred(Column(LargeBinary, nullable=True))
    source_size_bytes = Column(Integer, nullable=True)
    format_version = Column(String(32), nullable=False, default="CSV_V1")
    opening_balance = Column(Numeric(20, 2), nullable=True)
    closing_balance = Column(Numeric(20, 2), nullable=True)
    row_count = Column(Integer, nullable=False)
    imported_count = Column(Integer, nullable=False)
    duplicate_count = Column(Integer, nullable=False)
    status = Column(String(32), nullable=False, default="COMPLETED")


class BankStatementImportLine(Base):
    """Immutable source-row provenance for an imported or previously known movement."""

    __tablename__ = "bank_statement_import_lines"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "statement_import_id",
            "line_number",
            name="uq_bank_statement_import_lines_org_number",
        ),
        UniqueConstraint(
            "organization_id",
            "statement_import_id",
            "external_id",
            name="uq_bank_statement_import_lines_org_external",
        ),
        ForeignKeyConstraint(
            ["organization_id", "statement_import_id"],
            ["bank_statement_imports.organization_id", "bank_statement_imports.id"],
            name="fk_bank_statement_import_lines_org_import",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["organization_id", "bank_transaction_id"],
            ["bank_transactions.organization_id", "bank_transactions.id"],
            name="fk_bank_statement_import_lines_org_transaction",
            ondelete="RESTRICT",
        ),
        CheckConstraint("line_number >= 2", name="ck_bank_statement_import_lines_source_line"),
        CheckConstraint(
            "status IN ('IMPORTED', 'DUPLICATE')",
            name="ck_bank_statement_import_lines_status",
        ),
        CheckConstraint(
            "row_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bank_statement_import_lines_row_hash_sha256",
        ).ddl_if(dialect="postgresql"),
        Index(
            "ix_bank_statement_import_lines_org_transaction",
            "organization_id",
            "bank_transaction_id",
        ),
    )

    organization_id = Column(
        String,
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    statement_import_id = Column(String, nullable=False)
    line_number = Column(Integer, nullable=False)
    external_id = Column(String(100), nullable=False)
    bank_transaction_id = Column(String, nullable=False)
    row_hash = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False)
