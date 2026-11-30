"""Link approved supplier-invoice coding to a balanced DRAFT journal entry.

Revision ID: 20261130_0044
Revises: 20261130_0043
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261130_0044"
down_revision: Union[str, None] = "20261130_0043"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "supplier_invoice_journal_drafts",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("invoice_id", sa.String(), nullable=False),
        sa.Column("coding_id", sa.String(), nullable=False),
        sa.Column("journal_entry_id", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "id",
            name="uq_supplier_invoice_journal_drafts_org_id",
        ),
        sa.UniqueConstraint(
            "organization_id", "invoice_id",
            name="uq_supplier_invoice_journal_drafts_org_invoice",
        ),
        sa.UniqueConstraint(
            "organization_id", "coding_id",
            name="uq_supplier_invoice_journal_drafts_org_coding",
        ),
        sa.UniqueConstraint(
            "organization_id", "journal_entry_id",
            name="uq_supplier_invoice_journal_drafts_org_journal",
        ),
        sa.UniqueConstraint(
            "organization_id", "idempotency_key",
            name="uq_supplier_invoice_journal_drafts_org_idempotency",
        ),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name="ck_supplier_invoice_journal_drafts_idempotency_not_blank",
        ),
        sa.CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_supplier_invoice_journal_drafts_request_hash",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="fk_supplier_invoice_journal_drafts_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"],
            name="fk_supplier_invoice_journal_drafts_creator",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "invoice_id"],
            ["supplier_invoices.organization_id", "supplier_invoices.id"],
            name="fk_supplier_invoice_journal_drafts_org_invoice",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "coding_id"],
            ["supplier_invoice_accounting_codings.organization_id", "supplier_invoice_accounting_codings.id"],
            name="fk_supplier_invoice_journal_drafts_org_coding",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "journal_entry_id"],
            ["journal_entries.organization_id", "journal_entries.id"],
            name="fk_supplier_invoice_journal_drafts_org_journal",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_supplier_invoice_journal_drafts_organization_id",
        "supplier_invoice_journal_drafts",
        ["organization_id"],
    )
    op.create_index(
        "ix_supplier_invoice_journal_drafts_invoice_id",
        "supplier_invoice_journal_drafts",
        ["invoice_id"],
    )
    op.create_index(
        "ix_supplier_invoice_journal_drafts_coding_id",
        "supplier_invoice_journal_drafts",
        ["coding_id"],
    )
    op.create_index(
        "ix_supplier_invoice_journal_drafts_journal_entry_id",
        "supplier_invoice_journal_drafts",
        ["journal_entry_id"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_ap_invoice_journal_draft()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_invoice supplier_invoices%ROWTYPE;
            v_coding supplier_invoice_accounting_codings%ROWTYPE;
            v_journal journal_entries%ROWTYPE;
            v_period fiscal_periods%ROWTYPE;
            v_currency text;
            v_actor_active boolean;
            v_actor_superuser boolean;
            v_membership_active boolean;
            v_membership_role text;
            v_account_id text;
            v_account_active boolean;
            v_coding_line_count bigint;
            v_journal_line_count bigint;
            v_expected_line_count bigint;
            v_last_line integer;
            v_line_total numeric(20,2);
            v_expected_payable_line integer;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Supplier-invoice journal provenance is immutable'
                    USING ERRCODE = '55000';
            END IF;

            SELECT * INTO v_invoice
              FROM supplier_invoices
             WHERE organization_id = NEW.organization_id
               AND id = NEW.invoice_id
             FOR UPDATE;
            IF NOT FOUND OR v_invoice.status::text <> 'APPROVED' THEN
                RAISE EXCEPTION 'Journal draft requires an approved supplier invoice'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_coding
              FROM supplier_invoice_accounting_codings
             WHERE organization_id = NEW.organization_id
               AND invoice_id = NEW.invoice_id
               AND id = NEW.coding_id
             FOR UPDATE;
            IF NOT FOUND OR v_coding.status <> 'APPROVED' THEN
                RAISE EXCEPTION 'Journal draft requires approved coding for the same invoice'
                    USING ERRCODE = '23514';
            END IF;

            SELECT functional_currency_code INTO v_currency
              FROM organizations
             WHERE id = NEW.organization_id;
            IF v_currency IS NULL
               OR v_currency <> v_invoice.currency_code
               OR v_currency <> v_coding.currency_code_snapshot THEN
                RAISE EXCEPTION 'Supplier invoice and coding must use the organization functional currency'
                    USING ERRCODE = '23514';
            END IF;

            IF v_invoice.subtotal IS DISTINCT FROM v_coding.subtotal_snapshot
               OR v_invoice.tax_amount IS DISTINCT FROM v_coding.tax_amount_snapshot
               OR v_invoice.total_amount IS DISTINCT FROM v_coding.total_amount_snapshot
               OR v_invoice.total_amount <> v_invoice.subtotal + v_invoice.tax_amount THEN
                RAISE EXCEPTION 'Approved coding amounts no longer match the supplier invoice'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.created_by IN (
                v_invoice.created_by,
                v_invoice.approved_by,
                v_coding.created_by,
                v_coding.decided_by
            ) THEN
                RAISE EXCEPTION 'Journal draft creator must be segregated from invoice and coding actors'
                    USING ERRCODE = '23514';
            END IF;

            SELECT is_active, is_superuser
              INTO v_actor_active, v_actor_superuser
              FROM users
             WHERE id = NEW.created_by
             FOR SHARE;
            IF NOT FOUND OR NOT v_actor_active THEN
                RAISE EXCEPTION 'Journal draft creator must be an active user'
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
                    RAISE EXCEPTION 'Journal draft creator must be an active accountant or administrator in this organization'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            SELECT * INTO v_journal
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.journal_entry_id
             FOR UPDATE;
            IF NOT FOUND
               OR v_journal.status::text <> 'DRAFT'
               OR v_journal.created_by IS DISTINCT FROM NEW.created_by
               OR v_journal.idempotency_key IS DISTINCT FROM ('ap-invoice:' || NEW.idempotency_key)
               OR v_journal.reference IS DISTINCT FROM v_invoice.invoice_number THEN
                RAISE EXCEPTION 'Source journal must be a DRAFT created for this invoice request'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_period
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id
               AND id = v_journal.fiscal_period_id
             FOR UPDATE;
            IF NOT FOUND
               OR v_period.status::text <> 'OPEN'
               OR v_journal.entry_date < v_period.start_date
               OR v_journal.entry_date > v_period.end_date THEN
                RAISE EXCEPTION 'Source journal must belong to an open fiscal period and fall within its dates'
                    USING ERRCODE = '23514';
            END IF;

            IF v_coding.tax_amount_snapshot > 0
               AND v_coding.tax_component_account_id IS NULL THEN
                RAISE EXCEPTION 'Approved coding must explicitly select a tax-component account'
                    USING ERRCODE = '23514';
            END IF;
            IF v_coding.tax_amount_snapshot = 0
               AND v_coding.tax_component_account_id IS NOT NULL THEN
                RAISE EXCEPTION 'A tax-component account is not allowed when the coded tax amount is zero'
                    USING ERRCODE = '23514';
            END IF;
            IF v_coding.tax_component_account_id = v_coding.payable_account_id THEN
                RAISE EXCEPTION 'Tax-component and supplier-payable accounts must be different'
                    USING ERRCODE = '23514';
            END IF;
            IF EXISTS (
                SELECT 1
                  FROM supplier_invoice_accounting_coding_lines
                 WHERE organization_id = NEW.organization_id
                   AND coding_id = NEW.coding_id
                   AND account_id = v_coding.payable_account_id
            ) THEN
                RAISE EXCEPTION 'Subtotal allocations cannot use the supplier-payable account'
                    USING ERRCODE = '23514';
            END IF;

            SELECT count(*), coalesce(max(line_number), 0), coalesce(sum(amount), 0)
              INTO v_coding_line_count, v_last_line, v_line_total
              FROM supplier_invoice_accounting_coding_lines
             WHERE organization_id = NEW.organization_id
               AND coding_id = NEW.coding_id;
            IF v_line_total <> v_coding.subtotal_snapshot
               OR (v_coding.subtotal_snapshot > 0 AND v_coding_line_count = 0)
               OR (v_coding.subtotal_snapshot = 0 AND v_coding_line_count <> 0) THEN
                RAISE EXCEPTION 'Approved coding debit allocations must equal the invoice subtotal'
                    USING ERRCODE = '23514';
            END IF;

            SELECT count(*) INTO v_journal_line_count
              FROM journal_entry_lines
             WHERE journal_entry_id = NEW.journal_entry_id;
            v_expected_line_count := v_coding_line_count
                + CASE WHEN v_coding.tax_amount_snapshot > 0 THEN 2 ELSE 1 END;
            IF v_journal_line_count <> v_expected_line_count THEN
                RAISE EXCEPTION 'Source journal line count does not match approved invoice coding'
                    USING ERRCODE = '23514';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM supplier_invoice_accounting_coding_lines c
                  LEFT JOIN journal_entry_lines j
                    ON j.journal_entry_id = NEW.journal_entry_id
                   AND j.line_number = c.line_number
                 WHERE c.organization_id = NEW.organization_id
                   AND c.coding_id = NEW.coding_id
                   AND (
                       j.id IS NULL
                       OR j.account_id IS DISTINCT FROM c.account_id
                       OR j.debit IS DISTINCT FROM c.amount
                       OR j.credit IS DISTINCT FROM 0::numeric
                   )
            ) THEN
                RAISE EXCEPTION 'Source journal subtotal lines do not match approved account allocations'
                    USING ERRCODE = '23514';
            END IF;

            IF v_coding.tax_amount_snapshot > 0 AND NOT EXISTS (
                SELECT 1
                  FROM journal_entry_lines
                 WHERE journal_entry_id = NEW.journal_entry_id
                   AND line_number = v_last_line + 1
                   AND account_id = v_coding.tax_component_account_id
                   AND debit = v_coding.tax_amount_snapshot
                   AND credit = 0
            ) THEN
                RAISE EXCEPTION 'Source journal tax-component line does not match the manually selected account'
                    USING ERRCODE = '23514';
            END IF;

            v_expected_payable_line := v_last_line
                + CASE WHEN v_coding.tax_amount_snapshot > 0 THEN 2 ELSE 1 END;
            IF NOT EXISTS (
                SELECT 1
                  FROM journal_entry_lines
                 WHERE journal_entry_id = NEW.journal_entry_id
                   AND line_number = v_expected_payable_line
                   AND account_id = v_coding.payable_account_id
                   AND debit = 0
                   AND credit = v_coding.total_amount_snapshot
            ) THEN
                RAISE EXCEPTION 'Source journal payable line does not match the approved supplier liability'
                    USING ERRCODE = '23514';
            END IF;

            FOR v_account_id IN
                SELECT DISTINCT account_id
                  FROM journal_entry_lines
                 WHERE journal_entry_id = NEW.journal_entry_id
                 ORDER BY account_id
            LOOP
                SELECT is_active INTO v_account_active
                  FROM accounts
                 WHERE organization_id = NEW.organization_id
                   AND id = v_account_id
                 FOR SHARE;
                IF NOT FOUND OR NOT v_account_active THEN
                    RAISE EXCEPTION 'All source journal accounts must remain active and tenant-owned'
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
        CREATE TRIGGER trg_ap_invoice_journal_draft_guard
        BEFORE INSERT OR UPDATE OR DELETE ON supplier_invoice_journal_drafts
        FOR EACH ROW EXECUTE FUNCTION fip_guard_ap_invoice_journal_draft();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_ap_invoice_linked_journal()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_link_exists boolean;
            v_account_id text;
            v_account_active boolean;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                SELECT EXISTS (
                    SELECT 1 FROM supplier_invoice_journal_drafts
                     WHERE organization_id = OLD.organization_id
                       AND journal_entry_id = OLD.id
                ) INTO v_link_exists;
                IF v_link_exists THEN
                    RAISE EXCEPTION 'A journal linked to a supplier invoice cannot be deleted'
                        USING ERRCODE = '55000';
                END IF;
                RETURN OLD;
            END IF;

            SELECT EXISTS (
                SELECT 1 FROM supplier_invoice_journal_drafts
                 WHERE organization_id = OLD.organization_id
                   AND journal_entry_id = OLD.id
            ) INTO v_link_exists;
            IF NOT v_link_exists THEN
                RETURN NEW;
            END IF;

            IF (to_jsonb(NEW) - 'status' - 'posted_at' - 'posted_by' - 'updated_at')
               IS DISTINCT FROM
               (to_jsonb(OLD) - 'status' - 'posted_at' - 'posted_by' - 'updated_at') THEN
                RAISE EXCEPTION 'A supplier-invoice source journal is immutable after draft creation'
                    USING ERRCODE = '55000';
            END IF;

            IF OLD.status::text = 'DRAFT' AND NEW.status::text = 'POSTED' THEN
                IF NEW.posted_at IS NULL OR NEW.posted_by IS NULL THEN
                    RAISE EXCEPTION 'Posting a supplier-invoice journal requires posted metadata'
                        USING ERRCODE = '23514';
                END IF;

                -- Accounts can be deactivated after draft creation. Re-lock and
                -- revalidate every linked account at posting time so a concurrent
                -- deactivation cannot slip between this check and the POSTED state.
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
                        RAISE EXCEPTION 'A supplier-invoice journal account is inactive or no longer tenant-owned'
                            USING ERRCODE = '23514';
                    END IF;
                END LOOP;
                RETURN NEW;
            END IF;

            IF OLD.status::text = 'POSTED' AND NEW.status::text = 'REVERSED' THEN
                IF NEW.posted_at IS DISTINCT FROM OLD.posted_at
                   OR NEW.posted_by IS DISTINCT FROM OLD.posted_by THEN
                    RAISE EXCEPTION 'Reversing a supplier-invoice journal cannot rewrite posting metadata'
                        USING ERRCODE = '55000';
                END IF;
                RETURN NEW;
            END IF;

            RAISE EXCEPTION 'Only posting or reversing a linked supplier-invoice journal is allowed'
                USING ERRCODE = '55000';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ap_invoice_linked_journal_guard
        BEFORE UPDATE OR DELETE ON journal_entries
        FOR EACH ROW EXECUTE FUNCTION fip_guard_ap_invoice_linked_journal();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_ap_invoice_linked_line()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_journal_entry_id text;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                v_journal_entry_id := OLD.journal_entry_id;
            ELSE
                v_journal_entry_id := NEW.journal_entry_id;
            END IF;

            IF EXISTS (
                SELECT 1 FROM supplier_invoice_journal_drafts
                 WHERE journal_entry_id = v_journal_entry_id
            ) THEN
                RAISE EXCEPTION 'Journal lines linked to a supplier invoice are immutable'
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
        CREATE TRIGGER trg_ap_invoice_linked_line_guard
        BEFORE INSERT OR UPDATE OR DELETE ON journal_entry_lines
        FOR EACH ROW EXECUTE FUNCTION fip_guard_ap_invoice_linked_line();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_ap_invoice_linked_line_guard ON journal_entry_lines")
    op.execute("DROP TRIGGER IF EXISTS trg_ap_invoice_linked_journal_guard ON journal_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_ap_invoice_journal_draft_guard ON supplier_invoice_journal_drafts")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_ap_invoice_linked_line()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_ap_invoice_linked_journal()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_ap_invoice_journal_draft()")
    op.drop_table("supplier_invoice_journal_drafts")
