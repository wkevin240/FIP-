"""Add maker-checker void lifecycle and replacement versions for AR journals.

Revision ID: 20261201_0047
Revises: 20261201_0046
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261201_0047"
down_revision: Union[str, None] = "20261201_0046"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "customer_invoice_journal_entries",
        sa.Column("version_number", sa.Integer(), nullable=False, server_default="1"),
    )
    op.alter_column("customer_invoice_journal_entries", "version_number", server_default=None)
    op.drop_constraint(
        "uq_customer_invoice_journal_entries_org_invoice",
        "customer_invoice_journal_entries",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_customer_invoice_journal_entries_org_invoice_version",
        "customer_invoice_journal_entries",
        ["organization_id", "invoice_id", "version_number"],
    )
    op.create_check_constraint(
        "ck_customer_invoice_journal_entries_version_positive",
        "customer_invoice_journal_entries",
        "version_number > 0",
    )

    op.create_table(
        "customer_invoice_journal_entry_void_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("source_link_id", sa.String(), nullable=False),
        sa.Column("sequence_number", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=1000), nullable=False),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "source_link_id", "sequence_number",
            name="uq_ar_invoice_journal_void_event_sequence",
        ),
        sa.UniqueConstraint(
            "organization_id", "source_link_id", "request_id", "event_type",
            name="uq_ar_invoice_journal_void_event_request_type",
        ),
        sa.CheckConstraint(
            "sequence_number > 0",
            name="ck_ar_invoice_journal_void_event_sequence_positive",
        ),
        sa.CheckConstraint(
            "event_type IN ('VOID_REQUESTED', 'VOID_APPROVED', 'VOID_REJECTED')",
            name="ck_ar_invoice_journal_void_event_type",
        ),
        sa.CheckConstraint(
            "length(btrim(request_id)) > 0",
            name="ck_ar_invoice_journal_void_event_request_not_blank",
        ),
        sa.CheckConstraint(
            "length(btrim(reason)) > 0",
            name="ck_ar_invoice_journal_void_event_reason_not_blank",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "source_link_id"],
            [
                "customer_invoice_journal_entries.organization_id",
                "customer_invoice_journal_entries.id",
            ],
            name="fk_ar_invoice_journal_void_event_source_link",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["users.id"],
            name="fk_ar_invoice_journal_void_event_actor",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_ar_invoice_journal_void_events_org_link_sequence",
        "customer_invoice_journal_entry_void_events",
        ["organization_id", "source_link_id", "sequence_number"],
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
               ('customer-invoice:' || v_invoice.id || ':recognition:v' || NEW.version_number::text) THEN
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
        CREATE OR REPLACE FUNCTION fip_guard_customer_invoice_journal_entry_version()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_previous_version integer;
            v_previous_link_id text;
            v_previous_creator text;
            v_last_event_type text;
            v_journal_status text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Customer-invoice journal provenance versions are append-only'
                    USING ERRCODE = '55000';
            END IF;

            SELECT version_number, id, created_by
              INTO v_previous_version, v_previous_link_id, v_previous_creator
              FROM customer_invoice_journal_entries
             WHERE organization_id = NEW.organization_id
               AND invoice_id = NEW.invoice_id
             ORDER BY version_number DESC
             LIMIT 1
             FOR UPDATE;

            IF NOT FOUND THEN
                IF NEW.version_number <> 1 THEN
                    RAISE EXCEPTION 'The first customer-invoice journal version must be version 1'
                        USING ERRCODE = '23514';
                END IF;
            ELSE
                IF NEW.version_number <> v_previous_version + 1 THEN
                    RAISE EXCEPTION 'Customer-invoice journal version sequence is not contiguous'
                        USING ERRCODE = '23514';
                END IF;

                SELECT event_type
                  INTO v_last_event_type
                  FROM customer_invoice_journal_entry_void_events
                 WHERE organization_id = NEW.organization_id
                   AND source_link_id = v_previous_link_id
                 ORDER BY sequence_number DESC
                 LIMIT 1;
                IF v_last_event_type IS DISTINCT FROM 'VOID_APPROVED' THEN
                    RAISE EXCEPTION 'A replacement customer-invoice journal requires an approved void of the prior version'
                        USING ERRCODE = '23514';
                END IF;

                IF NEW.created_by = v_previous_creator
                   OR EXISTS (
                       SELECT 1
                         FROM (
                             SELECT actor_id
                               FROM customer_invoice_journal_entry_void_events
                              WHERE organization_id = NEW.organization_id
                                AND source_link_id = v_previous_link_id
                              ORDER BY sequence_number DESC
                              LIMIT 2
                         ) prior_actors
                        WHERE prior_actors.actor_id = NEW.created_by
                   ) THEN
                    RAISE EXCEPTION 'Replacement journal creator must differ from the prior creator, requester and decision maker'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            SELECT status::text
              INTO v_journal_status
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.journal_entry_id
             FOR UPDATE;
            IF NOT FOUND OR v_journal_status <> 'DRAFT' THEN
                RAISE EXCEPTION 'A customer-invoice journal version must be linked while its journal is DRAFT'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_invoice_journal_entry_version_guard
        BEFORE INSERT ON customer_invoice_journal_entries
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_invoice_journal_entry_version();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_invoice_journal_entry_void_event()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_journal_entry_id text;
            v_invoice_id text;
            v_journal_creator text;
            v_period_id text;
            v_journal_status text;
            v_last_sequence integer;
            v_last_event_type text;
            v_last_request_id text;
            v_last_actor_id text;
            v_actor_active boolean;
            v_actor_superuser boolean;
            v_membership_active boolean;
            v_membership_role text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Customer-invoice journal void events are append-only'
                    USING ERRCODE = '55000';
            END IF;

            SELECT journal_entry_id, invoice_id, created_by
              INTO v_journal_entry_id, v_invoice_id, v_journal_creator
              FROM customer_invoice_journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.source_link_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer-invoice journal source link not found'
                    USING ERRCODE = '23503';
            END IF;

            -- Lock order matches posting: period -> journal -> invoice -> source link.
            SELECT fiscal_period_id
              INTO v_period_id
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = v_journal_entry_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer-invoice journal entry not found'
                    USING ERRCODE = '23503';
            END IF;

            PERFORM 1
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id
               AND id = v_period_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer-invoice journal fiscal period not found'
                    USING ERRCODE = '23503';
            END IF;

            SELECT status::text
              INTO v_journal_status
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = v_journal_entry_id
             FOR UPDATE;
            IF NOT FOUND OR v_journal_status <> 'DRAFT' THEN
                RAISE EXCEPTION 'Only an unposted DRAFT customer-invoice journal can enter the void lifecycle'
                    USING ERRCODE = '23514';
            END IF;

            PERFORM 1
              FROM customer_invoices
             WHERE organization_id = NEW.organization_id
               AND id = v_invoice_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer invoice not found for journal void'
                    USING ERRCODE = '23503';
            END IF;

            PERFORM 1
              FROM customer_invoice_journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.source_link_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer-invoice journal source link not found'
                    USING ERRCODE = '23503';
            END IF;

            SELECT sequence_number, event_type, request_id, actor_id
              INTO v_last_sequence, v_last_event_type, v_last_request_id, v_last_actor_id
              FROM customer_invoice_journal_entry_void_events
             WHERE organization_id = NEW.organization_id
               AND source_link_id = NEW.source_link_id
             ORDER BY sequence_number DESC
             LIMIT 1;

            IF NEW.sequence_number <> coalesce(v_last_sequence, 0) + 1 THEN
                RAISE EXCEPTION 'Customer-invoice journal void event sequence is not contiguous'
                    USING ERRCODE = '23514';
            END IF;
            IF length(btrim(NEW.reason)) = 0 OR length(btrim(NEW.request_id)) = 0 THEN
                RAISE EXCEPTION 'Customer-invoice journal void events require a request identifier and reason'
                    USING ERRCODE = '23514';
            END IF;

            SELECT is_active, is_superuser
              INTO v_actor_active, v_actor_superuser
              FROM users
             WHERE id = NEW.actor_id
             FOR SHARE;
            IF NOT FOUND OR NOT v_actor_active THEN
                RAISE EXCEPTION 'Customer-invoice journal void actor must be an active user'
                    USING ERRCODE = '23514';
            END IF;

            IF NOT coalesce(v_actor_superuser, false) THEN
                SELECT is_active, role::text
                  INTO v_membership_active, v_membership_role
                  FROM organization_memberships
                 WHERE organization_id = NEW.organization_id
                   AND user_id = NEW.actor_id
                 FOR SHARE;
                IF NOT FOUND OR NOT v_membership_active THEN
                    RAISE EXCEPTION 'Customer-invoice journal void actor must be an active organization member'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.event_type = 'VOID_REQUESTED' THEN
                IF v_last_event_type IS NOT NULL AND v_last_event_type <> 'VOID_REJECTED' THEN
                    RAISE EXCEPTION 'A customer-invoice journal void request is already pending or finalized'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id = v_journal_creator THEN
                    RAISE EXCEPTION 'Customer-invoice journal creator cannot request its own void'
                        USING ERRCODE = '23514';
                END IF;
                IF v_last_request_id IS NOT NULL AND NEW.request_id = v_last_request_id THEN
                    RAISE EXCEPTION 'A new customer-invoice journal void request must use a new request identifier'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT coalesce(v_actor_superuser, false)
                   AND v_membership_role NOT IN ('ACCOUNTANT', 'OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Only an accountant or administrator may request a customer-invoice journal void'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.event_type IN ('VOID_APPROVED', 'VOID_REJECTED') THEN
                IF v_last_event_type IS DISTINCT FROM 'VOID_REQUESTED'
                   OR NEW.request_id IS DISTINCT FROM v_last_request_id THEN
                    RAISE EXCEPTION 'A customer-invoice journal void decision must resolve the current request'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id IN (v_journal_creator, v_last_actor_id) THEN
                    RAISE EXCEPTION 'Void decision maker must differ from the journal creator and requester'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT coalesce(v_actor_superuser, false)
                   AND v_membership_role NOT IN ('MANAGER', 'OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Only a manager or administrator may decide a customer-invoice journal void'
                        USING ERRCODE = '23514';
                END IF;
            ELSE
                RAISE EXCEPTION 'Unsupported customer-invoice journal void event'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_invoice_journal_entry_void_event_guard
        BEFORE INSERT OR UPDATE OR DELETE ON customer_invoice_journal_entry_void_events
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_invoice_journal_entry_void_event();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_invoice_journal_void_post()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_source_link_id text;
            v_last_event_type text;
        BEGIN
            IF TG_OP = 'UPDATE'
               AND OLD.status::text = 'DRAFT'
               AND NEW.status::text = 'POSTED' THEN
                SELECT id
                  INTO v_source_link_id
                  FROM customer_invoice_journal_entries
                 WHERE organization_id = NEW.organization_id
                   AND journal_entry_id = NEW.id;
                IF FOUND THEN
                    SELECT event_type
                      INTO v_last_event_type
                      FROM customer_invoice_journal_entry_void_events
                     WHERE organization_id = NEW.organization_id
                       AND source_link_id = v_source_link_id
                     ORDER BY sequence_number DESC
                     LIMIT 1;
                    IF v_last_event_type IN ('VOID_REQUESTED', 'VOID_APPROVED') THEN
                        RAISE EXCEPTION 'A customer-invoice journal with a pending or approved void cannot be posted'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_invoice_journal_void_post_guard
        BEFORE UPDATE OF status ON journal_entries
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_invoice_journal_void_post();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM customer_invoice_journal_entry_void_events)
               OR EXISTS (
                   SELECT 1 FROM customer_invoice_journal_entries WHERE version_number > 1
               ) THEN
                RAISE EXCEPTION 'Cannot downgrade customer-invoice journal void lifecycle while events or replacement versions exist'
                    USING ERRCODE = '55000';
            END IF;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_customer_invoice_journal_void_post_guard ON journal_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_customer_invoice_journal_entry_void_event_guard ON customer_invoice_journal_entry_void_events")
    op.execute("DROP TRIGGER IF EXISTS trg_customer_invoice_journal_entry_version_guard ON customer_invoice_journal_entries")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_invoice_journal_void_post()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_invoice_journal_entry_void_event()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_customer_invoice_journal_entry_version()")

    op.drop_index(
        "ix_ar_invoice_journal_void_events_org_link_sequence",
        table_name="customer_invoice_journal_entry_void_events",
    )
    op.drop_table("customer_invoice_journal_entry_void_events")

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
    op.drop_constraint(
        "ck_customer_invoice_journal_entries_version_positive",
        "customer_invoice_journal_entries",
        type_="check",
    )
    op.drop_constraint(
        "uq_customer_invoice_journal_entries_org_invoice_version",
        "customer_invoice_journal_entries",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_customer_invoice_journal_entries_org_invoice",
        "customer_invoice_journal_entries",
        ["organization_id", "invoice_id"],
    )
    op.drop_column("customer_invoice_journal_entries", "version_number")
