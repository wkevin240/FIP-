"""Serialize period-close source mutations with approval and closure.

Revision ID: 20261201_0050
Revises: 20261201_0049
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261201_0050"
down_revision: Union[str, None] = "20261201_0049"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION fip_lock_open_fiscal_periods_for_source_mutation(
            p_old_organization_id text,
            p_old_source_date date,
            p_new_organization_id text,
            p_new_source_date date
        )
        RETURNS void
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_period record;
        BEGIN
            FOR v_period IN
                SELECT organization_id, id, status::text AS status
                  FROM fiscal_periods
                 WHERE (
                    p_old_organization_id IS NOT NULL
                    AND p_old_source_date IS NOT NULL
                    AND organization_id = p_old_organization_id
                    AND p_old_source_date BETWEEN start_date AND end_date
                 ) OR (
                    p_new_organization_id IS NOT NULL
                    AND p_new_source_date IS NOT NULL
                    AND organization_id = p_new_organization_id
                    AND p_new_source_date BETWEEN start_date AND end_date
                 )
                 ORDER BY organization_id, id
                 FOR UPDATE
            LOOP
                IF v_period.status <> 'OPEN' THEN
                    RAISE EXCEPTION
                        'Financial source mutation is blocked because fiscal period % is not OPEN',
                        v_period.id
                        USING ERRCODE = '55000';
                END IF;
            END LOOP;
        END;
        $$;
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION fip_guard_fiscal_period_source_date()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_old_organization_id text;
            v_new_organization_id text;
            v_old_source_date date;
            v_new_source_date date;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                v_old_organization_id := to_jsonb(OLD) ->> TG_ARGV[0];
                v_old_source_date := (to_jsonb(OLD) ->> TG_ARGV[1])::date;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                v_new_organization_id := to_jsonb(NEW) ->> TG_ARGV[0];
                v_new_source_date := (to_jsonb(NEW) ->> TG_ARGV[1])::date;
            END IF;
            PERFORM fip_lock_open_fiscal_periods_for_source_mutation(
                v_old_organization_id, v_old_source_date,
                v_new_organization_id, v_new_source_date
            );
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END;
        $$;
    """)

    for table_name, date_column in (
        ("customer_invoices", "invoice_date"),
        ("supplier_invoices", "invoice_date"),
        ("customer_receipts", "receipt_date"),
        ("bank_transactions", "transaction_date"),
    ):
        op.execute(f"""
            CREATE TRIGGER trg_{table_name}_period_source_guard
            BEFORE INSERT OR UPDATE OR DELETE ON {table_name}
            FOR EACH ROW
            EXECUTE FUNCTION fip_guard_fiscal_period_source_date(
                'organization_id', '{date_column}'
            );
        """)

    op.execute("""
        CREATE OR REPLACE FUNCTION fip_guard_fiscal_period_source_parent_date()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_old_organization_id text;
            v_new_organization_id text;
            v_old_parent_id text;
            v_new_parent_id text;
            v_old_source_date date;
            v_new_source_date date;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                v_old_organization_id := OLD.organization_id;
                v_old_parent_id := to_jsonb(OLD) ->> TG_ARGV[0];
                EXECUTE format(
                    'SELECT organization_id, %I FROM %I WHERE organization_id = $1 AND id = $2',
                    TG_ARGV[2], TG_ARGV[1]
                )
                INTO v_old_organization_id, v_old_source_date
                USING v_old_organization_id, v_old_parent_id;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                v_new_organization_id := NEW.organization_id;
                v_new_parent_id := to_jsonb(NEW) ->> TG_ARGV[0];
                EXECUTE format(
                    'SELECT organization_id, %I FROM %I WHERE organization_id = $1 AND id = $2',
                    TG_ARGV[2], TG_ARGV[1]
                )
                INTO v_new_organization_id, v_new_source_date
                USING v_new_organization_id, v_new_parent_id;
            END IF;
            PERFORM fip_lock_open_fiscal_periods_for_source_mutation(
                v_old_organization_id, v_old_source_date,
                v_new_organization_id, v_new_source_date
            );
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END;
        $$;
    """)

    for table_name, parent_column, parent_table, parent_date_column in (
        ("customer_receipt_allocations", "receipt_id", "customer_receipts", "receipt_date"),
        ("customer_receipt_allocation_reversals", "receipt_id", "customer_receipts", "receipt_date"),
        ("bank_reconciliation_events", "bank_transaction_id", "bank_transactions", "transaction_date"),
        ("supplier_payment_bank_reconciliation_events", "bank_transaction_id", "bank_transactions", "transaction_date"),
        ("customer_invoice_journal_entries", "invoice_id", "customer_invoices", "invoice_date"),
        ("supplier_invoice_journal_drafts", "invoice_id", "supplier_invoices", "invoice_date"),
    ):
        op.execute(f"""
            CREATE TRIGGER trg_{table_name}_period_source_guard
            BEFORE INSERT OR UPDATE OR DELETE ON {table_name}
            FOR EACH ROW
            EXECUTE FUNCTION fip_guard_fiscal_period_source_parent_date(
                '{parent_column}', '{parent_table}', '{parent_date_column}'
            );
        """)

    op.execute("""
        CREATE OR REPLACE FUNCTION fip_guard_fiscal_period_bank_ledger_link()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_old_organization_id text;
            v_new_organization_id text;
            v_old_event_id text;
            v_new_event_id text;
            v_old_source_date date;
            v_new_source_date date;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                v_old_organization_id := OLD.organization_id;
                v_old_event_id := OLD.reconciliation_event_id;
                EXECUTE format(
                    'SELECT bt.organization_id, bt.transaction_date
                       FROM %I e
                       JOIN bank_transactions bt
                         ON bt.organization_id = e.organization_id
                        AND bt.id = e.bank_transaction_id
                      WHERE e.organization_id = $1 AND e.id = $2',
                    TG_ARGV[0]
                )
                INTO v_old_organization_id, v_old_source_date
                USING v_old_organization_id, v_old_event_id;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                v_new_organization_id := NEW.organization_id;
                v_new_event_id := NEW.reconciliation_event_id;
                EXECUTE format(
                    'SELECT bt.organization_id, bt.transaction_date
                       FROM %I e
                       JOIN bank_transactions bt
                         ON bt.organization_id = e.organization_id
                        AND bt.id = e.bank_transaction_id
                      WHERE e.organization_id = $1 AND e.id = $2',
                    TG_ARGV[0]
                )
                INTO v_new_organization_id, v_new_source_date
                USING v_new_organization_id, v_new_event_id;
            END IF;
            PERFORM fip_lock_open_fiscal_periods_for_source_mutation(
                v_old_organization_id, v_old_source_date,
                v_new_organization_id, v_new_source_date
            );
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END;
        $$;
    """)

    for table_name, event_table in (
        ("bank_reconciliation_ledger_links", "bank_reconciliation_events"),
        ("supplier_payment_bank_reconciliation_ledger_links", "supplier_payment_bank_reconciliation_events"),
    ):
        op.execute(f"""
            CREATE TRIGGER trg_{table_name}_period_source_guard
            BEFORE INSERT OR UPDATE OR DELETE ON {table_name}
            FOR EACH ROW
            EXECUTE FUNCTION fip_guard_fiscal_period_bank_ledger_link(
                '{event_table}'
            );
        """)

    op.execute("""
        CREATE OR REPLACE FUNCTION fip_guard_fiscal_period_journal_provenance()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_source record;
            v_should_guard boolean := false;
        BEGIN
            IF TG_OP = 'INSERT' THEN
                v_should_guard := NEW.status::text IN ('POSTED', 'REVERSED');
            ELSE
                v_should_guard := (
                    NEW.status IS DISTINCT FROM OLD.status
                    AND NEW.status::text IN ('POSTED', 'REVERSED')
                );
            END IF;
            IF v_should_guard THEN
                FOR v_source IN
                    SELECT source_organization_id, source_date
                      FROM (
                        SELECT ci.organization_id AS source_organization_id,
                               ci.invoice_date AS source_date
                          FROM customer_invoice_journal_entries l
                          JOIN customer_invoices ci
                            ON ci.organization_id = l.organization_id
                           AND ci.id = l.invoice_id
                         WHERE l.organization_id = NEW.organization_id
                           AND l.journal_entry_id IN (NEW.id, NEW.reversal_of_id)
                        UNION
                        SELECT si.organization_id AS source_organization_id,
                               si.invoice_date AS source_date
                          FROM supplier_invoice_journal_drafts l
                          JOIN supplier_invoices si
                            ON si.organization_id = l.organization_id
                           AND si.id = l.invoice_id
                         WHERE l.organization_id = NEW.organization_id
                           AND l.journal_entry_id IN (NEW.id, NEW.reversal_of_id)
                      ) source_periods
                     ORDER BY source_organization_id, source_date
                LOOP
                    PERFORM fip_lock_open_fiscal_periods_for_source_mutation(
                        NULL, NULL,
                        v_source.source_organization_id,
                        v_source.source_date
                    );
                END LOOP;
            END IF;
            RETURN NEW;
        END;
        $$;
    """)

    op.execute("""
        CREATE TRIGGER trg_journal_entries_period_source_guard
        BEFORE INSERT OR UPDATE OF status ON journal_entries
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_fiscal_period_journal_provenance();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_journal_entries_period_source_guard ON journal_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payment_bank_reconciliation_ledger_links_period_source_guard ON supplier_payment_bank_reconciliation_ledger_links")
    op.execute("DROP TRIGGER IF EXISTS trg_bank_reconciliation_ledger_links_period_source_guard ON bank_reconciliation_ledger_links")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_fiscal_period_journal_provenance()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_fiscal_period_bank_ledger_link()")
    for table_name in (
        "customer_invoice_journal_entries",
        "supplier_invoice_journal_drafts",
        "customer_receipt_allocation_reversals",
        "customer_receipt_allocations",
        "bank_reconciliation_events",
        "supplier_payment_bank_reconciliation_events",
        "customer_invoices",
        "supplier_invoices",
        "customer_receipts",
        "bank_transactions",
    ):
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table_name}_period_source_guard ON {table_name}")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_fiscal_period_source_parent_date()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_fiscal_period_source_date()")
    op.execute("DROP FUNCTION IF EXISTS fip_lock_open_fiscal_periods_for_source_mutation(text, date, text, date)")
