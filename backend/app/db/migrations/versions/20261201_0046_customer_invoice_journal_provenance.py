"""Persist immutable customer-invoice to journal provenance.

Revision ID: 20261201_0046
Revises: 20261130_0045
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261201_0046"
down_revision: Union[str, None] = "20261130_0045"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "customer_invoice_journal_entries",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("invoice_id", sa.String(), nullable=False),
        sa.Column("journal_entry_id", sa.String(), nullable=False),
        sa.Column("receivable_account_id", sa.String(), nullable=False),
        sa.Column("revenue_account_id", sa.String(), nullable=False),
        sa.Column("tax_account_id", sa.String(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "id",
            name="uq_customer_invoice_journal_entries_org_id",
        ),
        sa.UniqueConstraint(
            "organization_id", "invoice_id",
            name="uq_customer_invoice_journal_entries_org_invoice",
        ),
        sa.UniqueConstraint(
            "organization_id", "journal_entry_id",
            name="uq_customer_invoice_journal_entries_org_journal",
        ),
        sa.UniqueConstraint(
            "organization_id", "idempotency_key",
            name="uq_customer_invoice_journal_entries_org_idempotency",
        ),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name="ck_customer_invoice_journal_entries_idempotency_not_blank",
        ),
        sa.CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_customer_invoice_journal_entries_request_hash",
        ),
        sa.CheckConstraint(
            "receivable_account_id <> revenue_account_id AND "
            "(tax_account_id IS NULL OR tax_account_id NOT IN "
            "(receivable_account_id, revenue_account_id))",
            name="ck_customer_invoice_journal_entries_accounts_distinct",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_customer_invoice_journal_entries_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_customer_invoice_journal_entries_creator",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "invoice_id"],
            ["customer_invoices.organization_id", "customer_invoices.id"],
            name="fk_customer_invoice_journal_entries_org_invoice",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "journal_entry_id"],
            ["journal_entries.organization_id", "journal_entries.id"],
            name="fk_customer_invoice_journal_entries_org_journal",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "receivable_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_customer_invoice_journal_entries_org_receivable_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "revenue_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_customer_invoice_journal_entries_org_revenue_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "tax_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_customer_invoice_journal_entries_org_tax_account",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_customer_invoice_journal_entries_organization_id",
        "customer_invoice_journal_entries",
        ["organization_id"],
    )
    op.create_index(
        "ix_customer_invoice_journal_entries_invoice_id",
        "customer_invoice_journal_entries",
        ["invoice_id"],
    )
    op.create_index(
        "ix_customer_invoice_journal_entries_journal_entry_id",
        "customer_invoice_journal_entries",
        ["journal_entry_id"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_invoice_journal_entry()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_invoice customer_invoices%ROWTYPE;
            v_journal journal_entries%ROWTYPE;
            v_period fiscal_periods%ROWTYPE;
            v_currency text;
            v_actor_active boolean;
            v_actor_superuser boolean;
            v_membership_active boolean;
            v_membership_role text;
            v_line_count bigint;
            v_expected_line_count bigint;
            v_tax_line_number integer;
            v_account_id text;
            v_account_active boolean;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Customer-invoice journal provenance is immutable'
                    USING ERRCODE = '55000';
            END IF;

            SELECT * INTO v_invoice
              FROM customer_invoices
             WHERE organization_id = NEW.organization_id
               AND id = NEW.invoice_id
             FOR UPDATE;
            IF NOT FOUND OR v_invoice.status::text <> 'ISSUED' THEN
                RAISE EXCEPTION 'Customer-invoice journal provenance requires an issued invoice'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.created_by IN (v_invoice.created_by, v_invoice.issued_by) THEN
                RAISE EXCEPTION 'Accounting journal creator must differ from invoice creator and issuer'
                    USING ERRCODE = '23514';
            END IF;

            SELECT is_active, is_superuser
              INTO v_actor_active, v_actor_superuser
              FROM users
             WHERE id = NEW.created_by
             FOR SHARE;
            IF NOT FOUND OR NOT v_actor_active THEN
                RAISE EXCEPTION 'Customer-invoice journal creator must be an active user'
                    USING ERRCODE = '23514';
            END IF;

            IF NOT coalesce(v_actor_superuser, false) THEN
                SELECT is_active, role::text
                  INTO v_membership_active, v_membership_role
                  FROM organization_memberships
                 WHERE organization_id = NEW.organization_id
                   AND user_id = NEW.created_by
                 FOR SHARE;
                IF NOT FOUND
                   OR NOT v_membership_active
                   OR v_membership_role NOT IN ('ACCOUNTANT', 'OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Customer-invoice journal creator must be an active accountant or administrator'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            SELECT functional_currency_code INTO v_currency
              FROM organizations
             WHERE id = NEW.organization_id
             FOR SHARE;
            IF v_currency IS NULL OR v_currency <> v_invoice.currency_code THEN
                RAISE EXCEPTION 'Customer invoice must use the configured organization functional currency'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.idempotency_key IS DISTINCT FROM
               ('customer-invoice:' || v_invoice.id || ':recognition:v1') THEN
                RAISE EXCEPTION 'Customer-invoice journal idempotency key does not match its source invoice'
                    USING ERRCODE = '23514';
            END IF;
            IF v_invoice.tax_amount > 0 AND NEW.tax_account_id IS NULL THEN
                RAISE EXCEPTION 'A tax account is required for a positive invoice tax component'
                    USING ERRCODE = '23514';
            END IF;
            IF v_invoice.tax_amount = 0 AND NEW.tax_account_id IS NOT NULL THEN
                RAISE EXCEPTION 'A tax account is not allowed when the invoice tax component is zero'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_journal
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.journal_entry_id
             FOR UPDATE;
            IF NOT FOUND
               OR v_journal.created_by IS DISTINCT FROM NEW.created_by
               OR v_journal.idempotency_key IS DISTINCT FROM NEW.idempotency_key
               OR v_journal.idempotency_hash IS DISTINCT FROM NEW.request_hash
               OR v_journal.reference IS DISTINCT FROM v_invoice.invoice_number
               OR v_journal.entry_date IS DISTINCT FROM v_invoice.invoice_date
               OR v_journal.status::text NOT IN ('DRAFT', 'POSTED', 'REVERSED') THEN
                RAISE EXCEPTION 'Source journal metadata does not match the issued customer invoice'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_period
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id
               AND id = v_journal.fiscal_period_id
             FOR SHARE;
            IF NOT FOUND
               OR v_journal.entry_date < v_period.start_date
               OR v_journal.entry_date > v_period.end_date
               OR (
                   v_journal.status::text = 'DRAFT'
                   AND v_period.status::text <> 'OPEN'
               ) THEN
                RAISE EXCEPTION 'Source journal must be dated within its fiscal period and a DRAFT must use an open period'
                    USING ERRCODE = '23514';
            END IF;

            SELECT count(*) INTO v_line_count
              FROM journal_entry_lines
             WHERE journal_entry_id = NEW.journal_entry_id;
            v_expected_line_count := 1
                + CASE WHEN v_invoice.subtotal > 0 THEN 1 ELSE 0 END
                + CASE WHEN v_invoice.tax_amount > 0 THEN 1 ELSE 0 END;
            IF v_line_count <> v_expected_line_count THEN
                RAISE EXCEPTION 'Source journal line count does not match the customer invoice components'
                    USING ERRCODE = '23514';
            END IF;

            IF NOT EXISTS (
                SELECT 1
                  FROM journal_entry_lines
                 WHERE journal_entry_id = NEW.journal_entry_id
                   AND line_number = 1
                   AND account_id = NEW.receivable_account_id
                   AND debit = v_invoice.total_amount
                   AND credit = 0
            ) THEN
                RAISE EXCEPTION 'Source journal receivable line does not match the customer invoice total'
                    USING ERRCODE = '23514';
            END IF;

            IF v_invoice.subtotal > 0 AND NOT EXISTS (
                SELECT 1
                  FROM journal_entry_lines
                 WHERE journal_entry_id = NEW.journal_entry_id
                   AND line_number = 2
                   AND account_id = NEW.revenue_account_id
                   AND debit = 0
                   AND credit = v_invoice.subtotal
            ) THEN
                RAISE EXCEPTION 'Source journal revenue line does not match the customer invoice subtotal'
                    USING ERRCODE = '23514';
            END IF;

            v_tax_line_number := 2 + CASE WHEN v_invoice.subtotal > 0 THEN 1 ELSE 0 END;
            IF v_invoice.tax_amount > 0 AND NOT EXISTS (
                SELECT 1
                  FROM journal_entry_lines
                 WHERE journal_entry_id = NEW.journal_entry_id
                   AND line_number = v_tax_line_number
                   AND account_id = NEW.tax_account_id
                   AND debit = 0
                   AND credit = v_invoice.tax_amount
            ) THEN
                RAISE EXCEPTION 'Source journal tax line does not match the customer invoice tax component'
                    USING ERRCODE = '23514';
            END IF;

            FOR v_account_id IN
                SELECT account_id
                  FROM unnest(ARRAY[
                      NEW.receivable_account_id,
                      NEW.revenue_account_id,
                      NEW.tax_account_id
                  ]) AS selected_accounts(account_id)
                 WHERE account_id IS NOT NULL
                 ORDER BY account_id
            LOOP
                SELECT is_active INTO v_account_active
                  FROM accounts
                 WHERE organization_id = NEW.organization_id
                   AND id = v_account_id
                 FOR SHARE;
                IF NOT FOUND OR NOT v_account_active THEN
                    RAISE EXCEPTION 'All customer-invoice journal accounts must be active and tenant-owned'
                        USING ERRCODE = '23514';
                END IF;
            END LOOP;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_invoice_journal_entry_guard
        BEFORE INSERT OR UPDATE OR DELETE ON customer_invoice_journal_entries
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_invoice_journal_entry();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_invoice_linked_journal()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_account_id text;
            v_account_active boolean;
        BEGIN
            IF EXISTS (
                SELECT 1
                  FROM customer_invoice_journal_entries
                 WHERE organization_id = OLD.organization_id
                   AND journal_entry_id = OLD.id
            ) THEN
                IF NEW.organization_id IS DISTINCT FROM OLD.organization_id
                   OR NEW.fiscal_period_id IS DISTINCT FROM OLD.fiscal_period_id
                   OR NEW.entry_date IS DISTINCT FROM OLD.entry_date
                   OR NEW.reference IS DISTINCT FROM OLD.reference
                   OR NEW.description IS DISTINCT FROM OLD.description
                   OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
                   OR NEW.idempotency_hash IS DISTINCT FROM OLD.idempotency_hash
                   OR NEW.created_by IS DISTINCT FROM OLD.created_by
                   OR NEW.reversal_of_id IS DISTINCT FROM OLD.reversal_of_id THEN
                    RAISE EXCEPTION 'Customer-invoice linked journal source fields are immutable'
                        USING ERRCODE = '55000';
                END IF;

                IF NEW.status IS DISTINCT FROM OLD.status THEN
                    IF NOT (
                        OLD.status::text = 'DRAFT'
                        AND NEW.status::text = 'POSTED'
                        AND NEW.posted_at IS NOT NULL
                        AND NEW.posted_by IS NOT NULL
                    ) AND NOT (
                        OLD.status::text = 'POSTED'
                        AND NEW.status::text = 'REVERSED'
                    ) THEN
                        RAISE EXCEPTION 'Customer-invoice linked journal has an invalid status transition'
                            USING ERRCODE = '55000';
                    END IF;
                ELSIF NEW.posted_at IS DISTINCT FROM OLD.posted_at
                   OR NEW.posted_by IS DISTINCT FROM OLD.posted_by THEN
                    RAISE EXCEPTION 'Customer-invoice linked journal posting metadata is immutable'
                        USING ERRCODE = '55000';
                END IF;

                IF OLD.status::text = 'DRAFT' AND NEW.status::text = 'POSTED' THEN
                    FOR v_account_id IN
                        SELECT DISTINCT account_id
                          FROM journal_entry_lines
                         WHERE journal_entry_id = NEW.id
                         ORDER BY account_id
                    LOOP
                        SELECT is_active INTO v_account_active
                          FROM accounts
                         WHERE organization_id = NEW.organization_id
                           AND id = v_account_id
                         FOR SHARE;
                        IF NOT FOUND OR NOT v_account_active THEN
                            RAISE EXCEPTION 'Customer-invoice linked journal accounts must remain active until posting'
                                USING ERRCODE = '23514';
                        END IF;
                    END LOOP;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_invoice_linked_journal_guard
        BEFORE UPDATE ON journal_entries
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_invoice_linked_journal();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_invoice_linked_journal_line()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_journal_entry_id text;
        BEGIN
            IF TG_OP = 'INSERT' THEN
                v_journal_entry_id := NEW.journal_entry_id;
            ELSIF TG_OP = 'DELETE' THEN
                v_journal_entry_id := OLD.journal_entry_id;
            ELSE
                IF EXISTS (
                    SELECT 1
                      FROM customer_invoice_journal_entries
                     WHERE journal_entry_id IN (OLD.journal_entry_id, NEW.journal_entry_id)
                ) THEN
                    RAISE EXCEPTION 'Customer-invoice linked journal lines are immutable'
                        USING ERRCODE = '55000';
                END IF;
                RETURN NEW;
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM customer_invoice_journal_entries
                 WHERE journal_entry_id = v_journal_entry_id
            ) THEN
                RAISE EXCEPTION 'Customer-invoice linked journal lines are immutable'
                    USING ERRCODE = '55000';
            END IF;
            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_invoice_linked_journal_line_guard
        BEFORE INSERT OR UPDATE OR DELETE ON journal_entry_lines
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_invoice_linked_journal_line();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_linked_customer_invoice()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF EXISTS (
                SELECT 1
                  FROM customer_invoice_journal_entries
                 WHERE organization_id = OLD.organization_id
                   AND invoice_id = OLD.id
            ) AND (
                NEW.organization_id IS DISTINCT FROM OLD.organization_id
                OR NEW.customer_id IS DISTINCT FROM OLD.customer_id
                OR NEW.invoice_number IS DISTINCT FROM OLD.invoice_number
                OR NEW.invoice_date IS DISTINCT FROM OLD.invoice_date
                OR NEW.due_date IS DISTINCT FROM OLD.due_date
                OR NEW.currency_code IS DISTINCT FROM OLD.currency_code
                OR NEW.subtotal IS DISTINCT FROM OLD.subtotal
                OR NEW.tax_amount IS DISTINCT FROM OLD.tax_amount
                OR NEW.total_amount IS DISTINCT FROM OLD.total_amount
                OR NEW.status IS DISTINCT FROM OLD.status
                OR NEW.issued_at IS DISTINCT FROM OLD.issued_at
                OR NEW.issued_by IS DISTINCT FROM OLD.issued_by
                OR NEW.created_by IS DISTINCT FROM OLD.created_by
            ) THEN
                RAISE EXCEPTION 'Customer invoice source fields are immutable after journal linkage'
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_invoice_linked_source_guard
        BEFORE UPDATE ON customer_invoices
        FOR EACH ROW EXECUTE FUNCTION fip_guard_linked_customer_invoice();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM customer_invoice_journal_entries) THEN
                RAISE EXCEPTION 'Cannot downgrade customer-invoice journal provenance while source links exist'
                    USING ERRCODE = '55000';
            END IF;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_customer_invoice_linked_source_guard ON customer_invoices")
    op.execute("DROP TRIGGER IF EXISTS trg_customer_invoice_linked_journal_line_guard ON journal_entry_lines")
    op.execute("DROP TRIGGER IF EXISTS trg_customer_invoice_linked_journal_guard ON journal_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_customer_invoice_journal_entry_guard ON customer_invoice_journal_entries")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_linked_customer_invoice()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_invoice_linked_journal_line()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_invoice_linked_journal()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_invoice_journal_entry()")
    op.drop_table("customer_invoice_journal_entries")
