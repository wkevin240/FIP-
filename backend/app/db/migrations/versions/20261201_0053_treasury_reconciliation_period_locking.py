"""Serialize AR/AP bank-reconciliation events and ledger links with period close.

Revision ID: 20261201_0053
Revises: 20261201_0052
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261201_0053"
down_revision: Union[str, None] = "20261201_0052"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_reconciliation_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_bank_transaction_id text;
            v_transaction_date date;
        BEGIN
            IF TG_TABLE_NAME IN (
                'bank_reconciliation_events',
                'supplier_payment_bank_reconciliation_events'
            ) THEN
                v_bank_transaction_id := NEW.bank_transaction_id;
            ELSIF TG_TABLE_NAME = 'bank_reconciliation_ledger_links' THEN
                SELECT bank_transaction_id
                  INTO v_bank_transaction_id
                  FROM bank_reconciliation_events
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.reconciliation_event_id;
            ELSIF TG_TABLE_NAME = 'supplier_payment_bank_reconciliation_ledger_links' THEN
                SELECT bank_transaction_id
                  INTO v_bank_transaction_id
                  FROM supplier_payment_bank_reconciliation_events
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.reconciliation_event_id;
            ELSE
                RAISE EXCEPTION 'Unsupported reconciliation period-lock trigger table'
                    USING ERRCODE = '55000';
            END IF;

            IF v_bank_transaction_id IS NULL THEN
                RAISE EXCEPTION 'Reconciliation source event for period lock was not found'
                    USING ERRCODE = '23503';
            END IF;

            SELECT transaction_date
              INTO v_transaction_date
              FROM bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = v_bank_transaction_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Bank transaction for reconciliation period lock was not found'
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
        CREATE TRIGGER trg_00_bank_reconciliation_event_period_lock
        BEFORE INSERT ON bank_reconciliation_events
        FOR EACH ROW EXECUTE FUNCTION fip_guard_reconciliation_period_lock();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_supplier_payment_reconciliation_event_period_lock
        BEFORE INSERT ON supplier_payment_bank_reconciliation_events
        FOR EACH ROW EXECUTE FUNCTION fip_guard_reconciliation_period_lock();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_bank_reconciliation_ledger_link_period_lock
        BEFORE INSERT ON bank_reconciliation_ledger_links
        FOR EACH ROW EXECUTE FUNCTION fip_guard_reconciliation_period_lock();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_supplier_payment_reconciliation_ledger_link_period_lock
        BEFORE INSERT ON supplier_payment_bank_reconciliation_ledger_links
        FOR EACH ROW EXECUTE FUNCTION fip_guard_reconciliation_period_lock();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_supplier_payment_reconciliation_ledger_link_period_lock "
        "ON supplier_payment_bank_reconciliation_ledger_links"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_bank_reconciliation_ledger_link_period_lock "
        "ON bank_reconciliation_ledger_links"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_supplier_payment_reconciliation_event_period_lock "
        "ON supplier_payment_bank_reconciliation_events"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_bank_reconciliation_event_period_lock "
        "ON bank_reconciliation_events"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_guard_reconciliation_period_lock()")
