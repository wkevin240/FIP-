"""Add tenant-scoped immutable bank statement ingestion.

Revision ID: 20261129_0032
Revises: 20261129_0031
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261129_0032"
down_revision: Union[str, None] = "20261129_0031"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_accounts_organization_id_id",
        "accounts",
        ["organization_id", "id"],
    )

    op.create_table(
        "treasury_bank_accounts",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("ledger_account_id", sa.String(), nullable=False),
        sa.Column("bank_name", sa.String(length=128), nullable=True),
        sa.Column("account_name", sa.String(length=255), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.CheckConstraint(
            "btrim(account_name) <> ''",
            name="ck_treasury_bank_accounts_name_not_blank",
        ),
        sa.CheckConstraint(
            "currency_code ~ '^[A-Z]{3}$'",
            name="ck_treasury_bank_accounts_currency_canonical",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_treasury_bank_accounts_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "ledger_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_treasury_bank_accounts_org_ledger",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_treasury_bank_accounts_created_by",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            name="uq_treasury_bank_accounts_org_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "ledger_account_id",
            name="uq_treasury_bank_accounts_org_ledger",
        ),
    )
    op.create_index(
        "ix_treasury_bank_accounts_org_active",
        "treasury_bank_accounts",
        ["organization_id", "is_active"],
    )

    op.create_table(
        "bank_statement_imports",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("treasury_bank_account_id", sa.String(), nullable=False),
        sa.Column("imported_by_user_id", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("source_filename", sa.String(length=255), nullable=False),
        sa.Column("format_version", sa.String(length=32), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False),
        sa.Column("imported_count", sa.Integer(), nullable=False),
        sa.Column("duplicate_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.CheckConstraint("row_count > 0", name="ck_bank_statement_imports_positive_rows"),
        sa.CheckConstraint(
            "imported_count >= 0 AND duplicate_count >= 0",
            name="ck_bank_statement_imports_non_negative_counts",
        ),
        sa.CheckConstraint(
            "imported_count + duplicate_count = row_count",
            name="ck_bank_statement_imports_count_reconciliation",
        ),
        sa.CheckConstraint(
            "status = 'COMPLETED'",
            name="ck_bank_statement_imports_completed_only",
        ),
        sa.CheckConstraint(
            "content_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bank_statement_imports_content_hash_sha256",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_bank_statement_imports_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "treasury_bank_account_id"],
            ["treasury_bank_accounts.organization_id", "treasury_bank_accounts.id"],
            name="fk_bank_statement_imports_org_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["imported_by_user_id"],
            ["users.id"],
            name="fk_bank_statement_imports_imported_by",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            name="uq_bank_statement_imports_org_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_bank_statement_imports_org_idempotency",
        ),
    )
    op.create_index(
        "ix_bank_statement_imports_org_account_created",
        "bank_statement_imports",
        ["organization_id", "treasury_bank_account_id", "created_at"],
    )

    op.create_table(
        "bank_transactions",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("treasury_bank_account_id", sa.String(), nullable=False),
        sa.Column("source_import_id", sa.String(), nullable=False),
        sa.Column("transaction_date", sa.Date(), nullable=False),
        sa.Column("value_date", sa.Date(), nullable=True),
        sa.Column("amount", sa.Numeric(precision=20, scale=2), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=False),
        sa.Column("reference", sa.String(length=100), nullable=True),
        sa.Column("external_id", sa.String(length=100), nullable=False),
        sa.Column("row_hash", sa.String(length=64), nullable=False),
        sa.CheckConstraint("amount <> 0", name="ck_bank_transactions_non_zero_amount"),
        sa.CheckConstraint(
            "btrim(external_id) <> ''",
            name="ck_bank_transactions_external_id_not_blank",
        ),
        sa.CheckConstraint(
            "btrim(description) <> ''",
            name="ck_bank_transactions_description_not_blank",
        ),
        sa.CheckConstraint(
            "row_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bank_transactions_row_hash_sha256",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_bank_transactions_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "treasury_bank_account_id"],
            ["treasury_bank_accounts.organization_id", "treasury_bank_accounts.id"],
            name="fk_bank_transactions_org_bank_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "source_import_id"],
            ["bank_statement_imports.organization_id", "bank_statement_imports.id"],
            name="fk_bank_transactions_org_source_import",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            name="uq_bank_transactions_org_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "treasury_bank_account_id",
            "external_id",
            name="uq_bank_transactions_org_account_external",
        ),
    )
    op.create_index(
        "ix_bank_transactions_org_account_date",
        "bank_transactions",
        ["organization_id", "treasury_bank_account_id", "transaction_date"],
    )

    op.create_table(
        "bank_statement_import_lines",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("statement_import_id", sa.String(), nullable=False),
        sa.Column("line_number", sa.Integer(), nullable=False),
        sa.Column("external_id", sa.String(length=100), nullable=False),
        sa.Column("bank_transaction_id", sa.String(), nullable=False),
        sa.Column("row_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.CheckConstraint(
            "line_number >= 2",
            name="ck_bank_statement_import_lines_source_line",
        ),
        sa.CheckConstraint(
            "status IN ('IMPORTED', 'DUPLICATE')",
            name="ck_bank_statement_import_lines_status",
        ),
        sa.CheckConstraint(
            "row_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bank_statement_import_lines_row_hash_sha256",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_bank_statement_import_lines_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "statement_import_id"],
            ["bank_statement_imports.organization_id", "bank_statement_imports.id"],
            name="fk_bank_statement_import_lines_org_import",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "bank_transaction_id"],
            ["bank_transactions.organization_id", "bank_transactions.id"],
            name="fk_bank_statement_import_lines_org_transaction",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "statement_import_id",
            "line_number",
            name="uq_bank_statement_import_lines_org_number",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "statement_import_id",
            "external_id",
            name="uq_bank_statement_import_lines_org_external",
        ),
    )
    op.create_index(
        "ix_bank_statement_import_lines_org_transaction",
        "bank_statement_import_lines",
        ["organization_id", "bank_transaction_id"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_enforce_treasury_actor_membership()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_actor_id varchar;
        BEGIN
            v_actor_id := to_jsonb(NEW) ->> TG_ARGV[0];
            IF v_actor_id IS NULL OR btrim(v_actor_id) = '' THEN
                RAISE EXCEPTION 'Treasury source actor is required' USING ERRCODE = '23514';
            END IF;
            PERFORM fip_assert_active_organization_actor(NEW.organization_id, v_actor_id);
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_treasury_bank_account_actor
        BEFORE INSERT ON treasury_bank_accounts
        FOR EACH ROW
        EXECUTE FUNCTION fip_enforce_treasury_actor_membership('created_by');
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_statement_import_actor
        BEFORE INSERT ON bank_statement_imports
        FOR EACH ROW
        EXECUTE FUNCTION fip_enforce_treasury_actor_membership('imported_by_user_id');
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_treasury_bank_account_ledger()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_ledger_active boolean;
        BEGIN
            SELECT is_active
              INTO v_ledger_active
              FROM accounts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.ledger_account_id
             FOR SHARE;

            IF NOT FOUND OR v_ledger_active IS NOT TRUE THEN
                RAISE EXCEPTION 'Treasury bank account requires an active tenant ledger account'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_treasury_bank_account_ledger
        BEFORE INSERT ON treasury_bank_accounts
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_treasury_bank_account_ledger();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_statement_import_source()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_bank_active boolean;
            v_ledger_active boolean;
        BEGIN
            SELECT bank_account.is_active, ledger_account.is_active
              INTO v_bank_active, v_ledger_active
              FROM treasury_bank_accounts AS bank_account
              JOIN accounts AS ledger_account
                ON ledger_account.organization_id = bank_account.organization_id
               AND ledger_account.id = bank_account.ledger_account_id
             WHERE bank_account.organization_id = NEW.organization_id
               AND bank_account.id = NEW.treasury_bank_account_id
             FOR SHARE OF bank_account, ledger_account;

            IF NOT FOUND OR v_bank_active IS NOT TRUE OR v_ledger_active IS NOT TRUE THEN
                RAISE EXCEPTION 'Bank statement import requires an active tenant bank and ledger account'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_statement_import_source
        BEFORE INSERT ON bank_statement_imports
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_bank_statement_import_source();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_transaction_source()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_import_account_id varchar;
            v_bank_active boolean;
            v_ledger_active boolean;
        BEGIN
            SELECT treasury_bank_account_id
              INTO v_import_account_id
              FROM bank_statement_imports
             WHERE organization_id = NEW.organization_id
               AND id = NEW.source_import_id
             FOR SHARE;

            IF NOT FOUND OR v_import_account_id IS DISTINCT FROM NEW.treasury_bank_account_id THEN
                RAISE EXCEPTION 'Bank transaction must reference an import for the same bank account'
                    USING ERRCODE = '23514';
            END IF;

            SELECT bank_account.is_active, ledger_account.is_active
              INTO v_bank_active, v_ledger_active
              FROM treasury_bank_accounts AS bank_account
              JOIN accounts AS ledger_account
                ON ledger_account.organization_id = bank_account.organization_id
               AND ledger_account.id = bank_account.ledger_account_id
             WHERE bank_account.organization_id = NEW.organization_id
               AND bank_account.id = NEW.treasury_bank_account_id
             FOR SHARE OF bank_account, ledger_account;

            IF NOT FOUND OR v_bank_active IS NOT TRUE OR v_ledger_active IS NOT TRUE THEN
                RAISE EXCEPTION 'Bank transaction requires an active tenant bank and ledger account'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_transaction_source
        BEFORE INSERT ON bank_transactions
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_bank_transaction_source();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_statement_import_line()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_import_account_id varchar;
            v_transaction_account_id varchar;
            v_transaction_source_import_id varchar;
            v_transaction_external_id varchar;
            v_transaction_row_hash varchar;
        BEGIN
            SELECT treasury_bank_account_id
              INTO v_import_account_id
              FROM bank_statement_imports
             WHERE organization_id = NEW.organization_id
               AND id = NEW.statement_import_id
             FOR SHARE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Bank statement import line references a missing import'
                    USING ERRCODE = '23503';
            END IF;

            SELECT treasury_bank_account_id, source_import_id, external_id, row_hash
              INTO v_transaction_account_id, v_transaction_source_import_id,
                   v_transaction_external_id, v_transaction_row_hash
              FROM bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = NEW.bank_transaction_id
             FOR SHARE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Bank statement import line references a missing transaction'
                    USING ERRCODE = '23503';
            END IF;

            IF v_import_account_id IS DISTINCT FROM v_transaction_account_id
               OR NEW.external_id IS DISTINCT FROM v_transaction_external_id
               OR NEW.row_hash IS DISTINCT FROM v_transaction_row_hash THEN
                RAISE EXCEPTION 'Bank statement import line does not match its source transaction'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.status = 'IMPORTED'
               AND v_transaction_source_import_id IS DISTINCT FROM NEW.statement_import_id THEN
                RAISE EXCEPTION 'Imported line must point to a transaction created by this import'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.status = 'DUPLICATE'
               AND v_transaction_source_import_id = NEW.statement_import_id THEN
                RAISE EXCEPTION 'Duplicate line must point to a transaction from an earlier import'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_statement_import_line_guard
        BEFORE INSERT ON bank_statement_import_lines
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_bank_statement_import_line();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_validate_bank_statement_import_counts()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_import_id varchar;
            v_expected_rows integer;
            v_expected_imported integer;
            v_expected_duplicates integer;
            v_actual_rows bigint;
            v_actual_imported bigint;
            v_actual_duplicates bigint;
        BEGIN
            IF TG_TABLE_NAME = 'bank_statement_imports' THEN
                v_import_id := NEW.id;
            ELSE
                v_import_id := NEW.statement_import_id;
            END IF;

            SELECT row_count, imported_count, duplicate_count
              INTO v_expected_rows, v_expected_imported, v_expected_duplicates
              FROM bank_statement_imports
             WHERE organization_id = NEW.organization_id
               AND id = v_import_id;

            IF NOT FOUND THEN
                RETURN NULL;
            END IF;

            SELECT COUNT(*),
                   COUNT(*) FILTER (WHERE status = 'IMPORTED'),
                   COUNT(*) FILTER (WHERE status = 'DUPLICATE')
              INTO v_actual_rows, v_actual_imported, v_actual_duplicates
              FROM bank_statement_import_lines
             WHERE organization_id = NEW.organization_id
               AND statement_import_id = v_import_id;

            IF v_actual_rows <> v_expected_rows
               OR v_actual_imported <> v_expected_imported
               OR v_actual_duplicates <> v_expected_duplicates THEN
                RAISE EXCEPTION 'Bank statement import line counts do not match the immutable batch summary'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_bank_import_counts_batch
        AFTER INSERT ON bank_statement_imports
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION fip_validate_bank_statement_import_counts();
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_bank_import_counts_line
        AFTER INSERT ON bank_statement_import_lines
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION fip_validate_bank_statement_import_counts();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_reject_bank_source_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only; create a new source record instead', TG_TABLE_NAME
                USING ERRCODE = '55000';
        END;
        $$;
        """
    )
    for table_name, trigger_name in (
        ("bank_transactions", "trg_bank_transactions_immutable"),
        ("bank_statement_imports", "trg_bank_imports_immutable"),
        ("bank_statement_import_lines", "trg_bank_import_lines_immutable"),
    ):
        op.execute(
            f"""
            CREATE TRIGGER {trigger_name}
            BEFORE UPDATE OR DELETE ON {table_name}
            FOR EACH ROW
            EXECUTE FUNCTION fip_reject_bank_source_mutation();
            """
        )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_treasury_bank_account_config()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Treasury bank account profiles cannot be deleted'
                    USING ERRCODE = '55000';
            END IF;

            IF NEW.organization_id IS DISTINCT FROM OLD.organization_id
               OR NEW.ledger_account_id IS DISTINCT FROM OLD.ledger_account_id
               OR NEW.bank_name IS DISTINCT FROM OLD.bank_name
               OR NEW.account_name IS DISTINCT FROM OLD.account_name
               OR NEW.currency_code IS DISTINCT FROM OLD.currency_code
               OR NEW.created_by IS DISTINCT FROM OLD.created_by THEN
                RAISE EXCEPTION 'Treasury bank account identity and currency are immutable'
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_treasury_bank_account_config
        BEFORE UPDATE OR DELETE ON treasury_bank_accounts
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_treasury_bank_account_config();
        """
    )


def downgrade() -> None:
    for table_name, trigger_name in (
        ("treasury_bank_accounts", "trg_treasury_bank_account_config"),
        ("bank_statement_import_lines", "trg_bank_import_lines_immutable"),
        ("bank_statement_imports", "trg_bank_imports_immutable"),
        ("bank_transactions", "trg_bank_transactions_immutable"),
        ("bank_statement_import_lines", "trg_bank_statement_import_line_guard"),
        ("bank_transactions", "trg_bank_transaction_source"),
        ("bank_statement_imports", "trg_bank_statement_import_source"),
        ("treasury_bank_accounts", "trg_treasury_bank_account_ledger"),
        ("bank_statement_imports", "trg_bank_statement_import_actor"),
        ("treasury_bank_accounts", "trg_treasury_bank_account_actor"),
        ("bank_statement_import_lines", "trg_bank_import_counts_line"),
        ("bank_statement_imports", "trg_bank_import_counts_batch"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS {trigger_name} ON {table_name}")

    for function_name in (
        "fip_guard_treasury_bank_account_config()",
        "fip_reject_bank_source_mutation()",
        "fip_validate_bank_statement_import_counts()",
        "fip_guard_bank_statement_import_line()",
        "fip_guard_bank_transaction_source()",
        "fip_guard_bank_statement_import_source()",
        "fip_guard_treasury_bank_account_ledger()",
        "fip_enforce_treasury_actor_membership()",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {function_name}")

    op.drop_index(
        "ix_bank_statement_import_lines_org_transaction",
        table_name="bank_statement_import_lines",
    )
    op.drop_table("bank_statement_import_lines")
    op.drop_index(
        "ix_bank_transactions_org_account_date",
        table_name="bank_transactions",
    )
    op.drop_table("bank_transactions")
    op.drop_index(
        "ix_bank_statement_imports_org_account_created",
        table_name="bank_statement_imports",
    )
    op.drop_table("bank_statement_imports")
    op.drop_index(
        "ix_treasury_bank_accounts_org_active",
        table_name="treasury_bank_accounts",
    )
    op.drop_table("treasury_bank_accounts")
    op.drop_constraint(
        "uq_accounts_organization_id_id",
        "accounts",
        type_="unique",
    )
