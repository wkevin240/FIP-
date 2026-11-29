"""Validate opening, running and closing balances for CSV_V2 statements.

Revision ID: 20261129_0034
Revises: 20261129_0033
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261129_0034"
down_revision: Union[str, None] = "20261129_0033"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("bank_statement_imports", sa.Column("opening_balance", sa.Numeric(20, 2), nullable=True))
    op.add_column("bank_statement_imports", sa.Column("closing_balance", sa.Numeric(20, 2), nullable=True))
    op.add_column("bank_transactions", sa.Column("running_balance", sa.Numeric(20, 2), nullable=True))
    op.create_check_constraint(
        "ck_bank_statement_imports_format_version",
        "bank_statement_imports",
        "format_version IN ('CSV_V1', 'CSV_V2')",
    )
    op.create_check_constraint(
        "ck_bank_statement_imports_balance_contract",
        "bank_statement_imports",
        "(format_version = 'CSV_V1' AND opening_balance IS NULL AND closing_balance IS NULL) "
        "OR (format_version = 'CSV_V2' AND opening_balance IS NOT NULL AND closing_balance IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_bank_statement_imports_balances_finite",
        "bank_statement_imports",
        "(opening_balance IS NULL OR opening_balance <> 'NaN'::numeric) "
        "AND (closing_balance IS NULL OR closing_balance <> 'NaN'::numeric)",
    )
    op.create_check_constraint(
        "ck_bank_transactions_running_balance_finite",
        "bank_transactions",
        "running_balance IS NULL OR running_balance <> 'NaN'::numeric",
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_transaction_source()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_import_account_id varchar;
            v_import_format_version varchar;
            v_bank_active boolean;
            v_ledger_active boolean;
        BEGIN
            SELECT treasury_bank_account_id, format_version
              INTO v_import_account_id, v_import_format_version
              FROM bank_statement_imports
             WHERE organization_id = NEW.organization_id
               AND id = NEW.source_import_id
             FOR SHARE;

            IF NOT FOUND OR v_import_account_id IS DISTINCT FROM NEW.treasury_bank_account_id THEN
                RAISE EXCEPTION 'Bank transaction must reference an import for the same bank account'
                    USING ERRCODE = '23514';
            END IF;

            IF (v_import_format_version = 'CSV_V2' AND NEW.running_balance IS NULL)
               OR (v_import_format_version = 'CSV_V1' AND NEW.running_balance IS NOT NULL) THEN
                RAISE EXCEPTION 'Bank transaction running balance does not match its statement format'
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
        CREATE OR REPLACE FUNCTION fip_validate_bank_statement_balance()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_import_id varchar;
            v_format_version varchar;
            v_opening_balance numeric;
            v_closing_balance numeric;
            v_expected_balance numeric;
            v_amount numeric;
            v_running_balance numeric;
        BEGIN
            IF TG_TABLE_NAME = 'bank_statement_imports' THEN
                v_import_id := NEW.id;
            ELSE
                v_import_id := NEW.statement_import_id;
            END IF;

            SELECT format_version, opening_balance, closing_balance
              INTO v_format_version, v_opening_balance, v_closing_balance
              FROM bank_statement_imports
             WHERE organization_id = NEW.organization_id
               AND id = v_import_id;

            IF NOT FOUND OR v_format_version = 'CSV_V1' THEN
                RETURN NULL;
            END IF;

            IF v_format_version <> 'CSV_V2'
               OR v_opening_balance IS NULL
               OR v_closing_balance IS NULL THEN
                RAISE EXCEPTION 'CSV_V2 statement balance metadata is incomplete'
                    USING ERRCODE = '23514';
            END IF;

            v_expected_balance := v_opening_balance;
            FOR v_amount, v_running_balance IN
                SELECT transaction.amount, transaction.running_balance
                  FROM bank_statement_import_lines AS source_line
                  JOIN bank_transactions AS transaction
                    ON transaction.organization_id = source_line.organization_id
                   AND transaction.id = source_line.bank_transaction_id
                 WHERE source_line.organization_id = NEW.organization_id
                   AND source_line.statement_import_id = v_import_id
                 ORDER BY source_line.line_number
            LOOP
                v_expected_balance := v_expected_balance + v_amount;
                IF v_running_balance IS DISTINCT FROM v_expected_balance THEN
                    RAISE EXCEPTION 'CSV_V2 running balance does not reconcile at source line order'
                        USING ERRCODE = '23514';
                END IF;
            END LOOP;

            IF v_expected_balance IS DISTINCT FROM v_closing_balance THEN
                RAISE EXCEPTION 'CSV_V2 closing balance does not reconcile to the imported movements'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_bank_statement_balance_batch
        AFTER INSERT ON bank_statement_imports
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION fip_validate_bank_statement_balance();
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_bank_statement_balance_line
        AFTER INSERT ON bank_statement_import_lines
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION fip_validate_bank_statement_balance();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_bank_statement_balance_line ON bank_statement_import_lines")
    op.execute("DROP TRIGGER IF EXISTS trg_bank_statement_balance_batch ON bank_statement_imports")
    op.execute("DROP FUNCTION IF EXISTS fip_validate_bank_statement_balance()")

    # Restore the CSV_V1-only transaction-source guard from migration 0032.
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

    op.drop_constraint("ck_bank_transactions_running_balance_finite", "bank_transactions", type_="check")
    op.drop_constraint("ck_bank_statement_imports_balances_finite", "bank_statement_imports", type_="check")
    op.drop_constraint("ck_bank_statement_imports_balance_contract", "bank_statement_imports", type_="check")
    op.drop_constraint("ck_bank_statement_imports_format_version", "bank_statement_imports", type_="check")
    op.drop_column("bank_transactions", "running_balance")
    op.drop_column("bank_statement_imports", "closing_balance")
    op.drop_column("bank_statement_imports", "opening_balance")
