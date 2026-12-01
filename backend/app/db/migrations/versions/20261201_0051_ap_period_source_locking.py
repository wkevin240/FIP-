"""Serialize Accounts Payable source mutations with fiscal-period close runs.

Revision ID: 20261201_0051
Revises: 20261201_0050
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261201_0051"
down_revision: Union[str, None] = "20261201_0050"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_invoice_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM fip_lock_open_periods_for_dates(
                    OLD.organization_id,
                    ARRAY[OLD.invoice_date]
                );
                RETURN OLD;
            ELSIF TG_OP = 'UPDATE' THEN
                IF OLD.organization_id IS DISTINCT FROM NEW.organization_id THEN
                    RAISE EXCEPTION 'Supplier invoice organization cannot be changed'
                        USING ERRCODE = '23514';
                END IF;
                PERFORM fip_lock_open_periods_for_dates(
                    NEW.organization_id,
                    ARRAY[OLD.invoice_date, NEW.invoice_date]
                );
            ELSE
                PERFORM fip_lock_open_periods_for_dates(
                    NEW.organization_id,
                    ARRAY[NEW.invoice_date]
                );
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_supplier_invoice_period_lock
        BEFORE INSERT OR UPDATE OR DELETE ON supplier_invoices
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_invoice_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_payment_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[NEW.payment_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_supplier_payment_period_lock
        BEFORE INSERT ON supplier_payments
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_payment_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_payment_allocation_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_payment_date date;
            v_invoice_date date;
        BEGIN
            SELECT payment.payment_date, invoice.invoice_date
              INTO v_payment_date, v_invoice_date
              FROM supplier_payments AS payment
              JOIN supplier_invoices AS invoice
                ON invoice.organization_id = payment.organization_id
               AND invoice.id = NEW.invoice_id
             WHERE payment.organization_id = NEW.organization_id
               AND payment.id = NEW.payment_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier payment or invoice for allocation period lock was not found'
                    USING ERRCODE = '23503';
            END IF;
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[v_payment_date, v_invoice_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_supplier_payment_allocation_period_lock
        BEFORE INSERT ON supplier_payment_allocations
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_payment_allocation_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_payment_reversal_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_payment_date date;
        BEGIN
            SELECT payment_date
              INTO v_payment_date
              FROM supplier_payments
             WHERE organization_id = NEW.organization_id
               AND id = NEW.payment_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier payment for reversal period lock was not found'
                    USING ERRCODE = '23503';
            END IF;
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[v_payment_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_supplier_payment_reversal_period_lock
        BEFORE INSERT ON supplier_payment_reversals
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_payment_reversal_period_lock();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_00_supplier_payment_reversal_period_lock ON supplier_payment_reversals")
    op.execute("DROP TRIGGER IF EXISTS trg_00_supplier_payment_allocation_period_lock ON supplier_payment_allocations")
    op.execute("DROP TRIGGER IF EXISTS trg_00_supplier_payment_period_lock ON supplier_payments")
    op.execute("DROP TRIGGER IF EXISTS trg_00_supplier_invoice_period_lock ON supplier_invoices")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_supplier_payment_reversal_period_lock()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_supplier_payment_allocation_period_lock()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_supplier_payment_period_lock()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_supplier_invoice_period_lock()")
