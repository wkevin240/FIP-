"""Serialize AR source mutations with fiscal-period close runs.

Revision ID: 20261201_0050
Revises: 20261201_0049
"""

from typing import Sequence, Union

from alembic import op

from app.db.migration_runtime_role import configured_runtime_role_sql


revision: str = "20261201_0050"
down_revision: Union[str, None] = "20261201_0049"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_lock_open_periods_for_dates(
            p_organization_id text,
            p_dates date[]
        )
        RETURNS void
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_period record;
        BEGIN
            FOR v_period IN
                SELECT id, status
                  FROM fiscal_periods
                 WHERE organization_id = p_organization_id
                   AND EXISTS (
                       SELECT 1
                         FROM unnest(coalesce(p_dates, ARRAY[]::date[]))
                              AS requested_dates(target_date)
                        WHERE requested_dates.target_date
                              BETWEEN fiscal_periods.start_date AND fiscal_periods.end_date
                   )
                 ORDER BY start_date, id
                 FOR UPDATE
            LOOP
                IF v_period.status::text <> 'OPEN' THEN
                    RAISE EXCEPTION 'Financial source records can only be changed while their fiscal period is OPEN'
                        USING ERRCODE = '23514';
                END IF;
            END LOOP;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_invoice_period_lock()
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
                    RAISE EXCEPTION 'Customer invoice organization cannot be changed'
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
        CREATE TRIGGER trg_00_customer_invoice_period_lock
        BEFORE INSERT OR UPDATE OR DELETE ON customer_invoices
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_invoice_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_receipt_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[NEW.receipt_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_customer_receipt_period_lock
        BEFORE INSERT ON customer_receipts
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_receipt_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_receipt_allocation_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_receipt_date date;
        BEGIN
            SELECT receipt_date
              INTO v_receipt_date
              FROM customer_receipts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.receipt_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer receipt for allocation period lock was not found'
                    USING ERRCODE = '23503';
            END IF;
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[v_receipt_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_customer_receipt_allocation_period_lock
        BEFORE INSERT ON customer_receipt_allocations
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_receipt_allocation_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_receipt_allocation_reversal_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_receipt_date date;
        BEGIN
            SELECT receipt_date
              INTO v_receipt_date
              FROM customer_receipts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.receipt_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer receipt for allocation reversal period lock was not found'
                    USING ERRCODE = '23503';
            END IF;
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[v_receipt_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_customer_receipt_allocation_reversal_period_lock
        BEFORE INSERT ON customer_receipt_allocation_reversals
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_receipt_allocation_reversal_period_lock();
        """
    )

    _, runtime_role_identifier, _ = configured_runtime_role_sql()
    op.execute(
        f"GRANT EXECUTE ON FUNCTION fip_lock_open_periods_for_dates(text, date[]) TO {runtime_role_identifier}"
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_customer_receipt_allocation_reversal_period_lock ON customer_receipt_allocation_reversals"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_customer_receipt_allocation_period_lock ON customer_receipt_allocations"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_customer_receipt_period_lock ON customer_receipts"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_customer_invoice_period_lock ON customer_invoices"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_receipt_allocation_reversal_period_lock()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_receipt_allocation_period_lock()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_receipt_period_lock()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_invoice_period_lock()")
    op.execute("DROP FUNCTION IF EXISTS fip_lock_open_periods_for_dates(text, date[])")
