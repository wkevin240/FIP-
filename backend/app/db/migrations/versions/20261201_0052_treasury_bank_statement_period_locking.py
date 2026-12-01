"""Serialize Treasury bank-statement source inserts with fiscal-period close runs.

Revision ID: 20261201_0052
Revises: 20261201_0051
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261201_0052"
down_revision: Union[str, None] = "20261201_0051"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_transaction_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[NEW.transaction_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_bank_transaction_period_lock
        BEFORE INSERT ON bank_transactions
        FOR EACH ROW EXECUTE FUNCTION fip_guard_bank_transaction_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_statement_import_line_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_transaction_date date;
        BEGIN
            SELECT transaction_date
              INTO v_transaction_date
              FROM bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = NEW.bank_transaction_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Bank transaction for statement-line period lock was not found'
                    USING ERRCODE = '23503';
            END IF;

            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[v_transaction_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_bank_statement_import_line_period_lock
        BEFORE INSERT ON bank_statement_import_lines
        FOR EACH ROW EXECUTE FUNCTION fip_guard_bank_statement_import_line_period_lock();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_bank_statement_import_line_period_lock ON bank_statement_import_lines"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_bank_transaction_period_lock ON bank_transactions"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_guard_bank_statement_import_line_period_lock()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_bank_transaction_period_lock()")
