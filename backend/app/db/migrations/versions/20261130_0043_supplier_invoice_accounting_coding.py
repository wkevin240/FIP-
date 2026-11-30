"""Add manually coded, maker-checker supplier-invoice accounting proposals.

Revision ID: 20261130_0043
Revises: 20261130_0042
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261130_0043"
down_revision: Union[str, None] = "20261130_0042"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "supplier_invoice_accounting_codings",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("invoice_id", sa.String(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("currency_code_snapshot", sa.String(length=3), nullable=False),
        sa.Column("subtotal_snapshot", sa.Numeric(20, 2), nullable=False),
        sa.Column("tax_amount_snapshot", sa.Numeric(20, 2), nullable=False),
        sa.Column("total_amount_snapshot", sa.Numeric(20, 2), nullable=False),
        sa.Column("payable_account_id", sa.String(), nullable=False),
        sa.Column("tax_component_account_id", sa.String(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("decided_by", sa.String(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "version > 0",
            name="ck_supplier_invoice_accounting_codings_version_positive",
        ),
        sa.CheckConstraint(
            "subtotal_snapshot >= 0 AND tax_amount_snapshot >= 0 AND total_amount_snapshot > 0",
            name="ck_supplier_invoice_accounting_codings_amounts_non_negative",
        ),
        sa.CheckConstraint(
            "total_amount_snapshot = subtotal_snapshot + tax_amount_snapshot",
            name="ck_supplier_invoice_accounting_codings_total_components",
        ),
        sa.CheckConstraint(
            "(tax_amount_snapshot = 0 AND tax_component_account_id IS NULL) OR "
            "(tax_amount_snapshot > 0 AND tax_component_account_id IS NOT NULL)",
            name="ck_supplier_invoice_accounting_codings_tax_account_presence",
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'APPROVED', 'REJECTED')",
            name="ck_supplier_invoice_accounting_codings_status",
        ),
        sa.CheckConstraint(
            "(status = 'DRAFT' AND decided_by IS NULL AND decided_at IS NULL AND decision_reason IS NULL) OR "
            "(status = 'APPROVED' AND decided_by IS NOT NULL AND decided_at IS NOT NULL) OR "
            "(status = 'REJECTED' AND decided_by IS NOT NULL AND decided_at IS NOT NULL "
            "AND decision_reason IS NOT NULL AND btrim(decision_reason) <> '')",
            name="ck_supplier_invoice_accounting_codings_decision_metadata",
        ),
        sa.CheckConstraint(
            "length(btrim(idempotency_key)) > 0",
            name="ck_supplier_invoice_accounting_codings_idempotency_not_blank",
        ),
        sa.CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_supplier_invoice_accounting_codings_request_hash_sha256",
        ),
        sa.CheckConstraint(
            "currency_code_snapshot ~ '^[A-Z]{3}$'",
            name="ck_supplier_invoice_accounting_codings_currency_code",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_supplier_invoice_accounting_codings_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "invoice_id"],
            ["supplier_invoices.organization_id", "supplier_invoices.id"],
            name="fk_supplier_invoice_accounting_codings_org_invoice",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "payable_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_supplier_invoice_accounting_codings_org_payable_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "tax_component_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_supplier_invoice_accounting_codings_org_tax_account",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_supplier_invoice_accounting_codings_creator",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by"],
            ["users.id"],
            name="fk_supplier_invoice_accounting_codings_decider",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            name="uq_supplier_invoice_accounting_codings_org_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "invoice_id",
            "version",
            name="uq_supplier_invoice_accounting_codings_invoice_version",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_supplier_invoice_accounting_codings_idempotency",
        ),
    )
    op.create_index(
        "ix_supplier_invoice_accounting_codings_organization_id",
        "supplier_invoice_accounting_codings",
        ["organization_id"],
    )
    op.create_index(
        "ix_supplier_invoice_accounting_codings_invoice_id",
        "supplier_invoice_accounting_codings",
        ["invoice_id"],
    )
    op.create_index(
        "ix_supplier_invoice_accounting_codings_org_invoice_version",
        "supplier_invoice_accounting_codings",
        ["organization_id", "invoice_id", "version"],
    )
    op.create_index(
        "uq_supplier_invoice_accounting_codings_active",
        "supplier_invoice_accounting_codings",
        ["organization_id", "invoice_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('DRAFT', 'APPROVED')"),
    )

    op.create_table(
        "supplier_invoice_accounting_coding_lines",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("coding_id", sa.String(), nullable=False),
        sa.Column("line_number", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.String(), nullable=False),
        sa.Column("amount", sa.Numeric(20, 2), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.CheckConstraint(
            "line_number > 0",
            name="ck_supplier_invoice_accounting_coding_lines_number_positive",
        ),
        sa.CheckConstraint(
            "amount > 0",
            name="ck_supplier_invoice_accounting_coding_lines_amount_positive",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_supplier_invoice_accounting_coding_lines_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "coding_id"],
            ["supplier_invoice_accounting_codings.organization_id", "supplier_invoice_accounting_codings.id"],
            name="fk_supplier_invoice_accounting_coding_lines_org_coding",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_supplier_invoice_accounting_coding_lines_org_account",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "coding_id",
            "line_number",
            name="uq_supplier_invoice_accounting_coding_lines_number",
        ),
    )
    op.create_index(
        "ix_supplier_invoice_accounting_coding_lines_organization_id",
        "supplier_invoice_accounting_coding_lines",
        ["organization_id"],
    )
    op.create_index(
        "ix_supplier_invoice_accounting_coding_lines_coding_id",
        "supplier_invoice_accounting_coding_lines",
        ["coding_id"],
    )
    op.create_index(
        "ix_supplier_invoice_accounting_coding_lines_account_id",
        "supplier_invoice_accounting_coding_lines",
        ["account_id"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_ap_coding_header()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_invoice supplier_invoices%ROWTYPE;
            v_currency text;
            v_account_active boolean;
            v_actor_allowed boolean;
            v_supplier_active boolean;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Supplier invoice accounting coding history cannot be deleted'
                    USING ERRCODE = '55000';
            END IF;

            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'DRAFT'
                   OR NEW.decided_by IS NOT NULL
                   OR NEW.decided_at IS NOT NULL
                   OR NEW.decision_reason IS NOT NULL THEN
                    RAISE EXCEPTION 'Supplier invoice accounting coding must start as DRAFT'
                        USING ERRCODE = '23514';
                END IF;

                SELECT * INTO v_invoice
                  FROM supplier_invoices
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.invoice_id
                 FOR UPDATE;
                IF NOT FOUND OR v_invoice.status::text <> 'APPROVED' THEN
                    RAISE EXCEPTION 'Accounting coding requires an approved supplier invoice'
                        USING ERRCODE = '23514';
                END IF;

                SELECT functional_currency_code INTO v_currency
                  FROM organizations
                 WHERE id = NEW.organization_id
                 FOR UPDATE;
                IF v_currency IS NULL OR v_currency <> v_invoice.currency_code
                   OR NEW.currency_code_snapshot <> v_invoice.currency_code THEN
                    RAISE EXCEPTION 'Supplier invoice currency must equal the configured functional currency'
                        USING ERRCODE = '23514';
                END IF;

                IF NEW.subtotal_snapshot IS DISTINCT FROM v_invoice.subtotal
                   OR NEW.tax_amount_snapshot IS DISTINCT FROM v_invoice.tax_amount
                   OR NEW.total_amount_snapshot IS DISTINCT FROM v_invoice.total_amount THEN
                    RAISE EXCEPTION 'Supplier invoice accounting coding amount snapshot is stale'
                        USING ERRCODE = '23514';
                END IF;

                SELECT is_active INTO v_supplier_active
                  FROM suppliers
                 WHERE organization_id = NEW.organization_id
                   AND id = v_invoice.supplier_id
                 FOR SHARE;
                IF NOT FOUND OR NOT v_supplier_active THEN
                    RAISE EXCEPTION 'Supplier must be active for accounting coding'
                        USING ERRCODE = '23514';
                END IF;

                SELECT is_active INTO v_account_active
                  FROM accounts
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.payable_account_id
                 FOR SHARE;
                IF NOT FOUND OR NOT v_account_active THEN
                    RAISE EXCEPTION 'Supplier payable account must be active and belong to this organization'
                        USING ERRCODE = '23514';
                END IF;

                IF NEW.tax_amount_snapshot > 0 THEN
                    SELECT is_active INTO v_account_active
                      FROM accounts
                     WHERE organization_id = NEW.organization_id
                       AND id = NEW.tax_component_account_id
                     FOR SHARE;
                    IF NOT FOUND OR NOT v_account_active THEN
                        RAISE EXCEPTION 'Tax component account must be active and belong to this organization'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;

                IF NEW.created_by IN (v_invoice.created_by, v_invoice.approved_by) THEN
                    RAISE EXCEPTION 'Accounting coding creator must differ from invoice creator and approver'
                        USING ERRCODE = '23514';
                END IF;

                SELECT EXISTS (
                    SELECT 1
                      FROM users u
                      LEFT JOIN organization_memberships m
                        ON m.user_id = u.id
                       AND m.organization_id = NEW.organization_id
                     WHERE u.id = NEW.created_by
                       AND u.is_active IS TRUE
                       AND (
                           u.is_superuser IS TRUE
                           OR (m.is_active IS TRUE AND m.role IN ('ACCOUNTANT', 'OWNER', 'ADMIN'))
                       )
                ) INTO v_actor_allowed;
                IF NOT v_actor_allowed THEN
                    RAISE EXCEPTION 'Coding creator must be an active authorized tenant member'
                        USING ERRCODE = '23514';
                END IF;

                RETURN NEW;
            END IF;

            IF TG_OP = 'UPDATE' THEN
                IF OLD.status <> 'DRAFT'
                   OR NEW.status NOT IN ('APPROVED', 'REJECTED') THEN
                    RAISE EXCEPTION 'Only a DRAFT coding can receive one final decision'
                        USING ERRCODE = '55000';
                END IF;

                IF NEW.id IS DISTINCT FROM OLD.id
                   OR NEW.organization_id IS DISTINCT FROM OLD.organization_id
                   OR NEW.invoice_id IS DISTINCT FROM OLD.invoice_id
                   OR NEW.version IS DISTINCT FROM OLD.version
                   OR NEW.currency_code_snapshot IS DISTINCT FROM OLD.currency_code_snapshot
                   OR NEW.subtotal_snapshot IS DISTINCT FROM OLD.subtotal_snapshot
                   OR NEW.tax_amount_snapshot IS DISTINCT FROM OLD.tax_amount_snapshot
                   OR NEW.total_amount_snapshot IS DISTINCT FROM OLD.total_amount_snapshot
                   OR NEW.payable_account_id IS DISTINCT FROM OLD.payable_account_id
                   OR NEW.tax_component_account_id IS DISTINCT FROM OLD.tax_component_account_id
                   OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
                   OR NEW.request_hash IS DISTINCT FROM OLD.request_hash
                   OR NEW.created_by IS DISTINCT FROM OLD.created_by THEN
                    RAISE EXCEPTION 'Supplier invoice accounting coding details are immutable'
                        USING ERRCODE = '55000';
                END IF;

                IF NEW.decided_by IS NULL OR NEW.decided_by = NEW.created_by
                   OR (NEW.status = 'REJECTED' AND length(btrim(coalesce(NEW.decision_reason, ''))) = 0) THEN
                    RAISE EXCEPTION 'A different reviewer and a rejection reason are required'
                        USING ERRCODE = '23514';
                END IF;

                SELECT EXISTS (
                    SELECT 1
                      FROM users u
                      LEFT JOIN organization_memberships m
                        ON m.user_id = u.id
                       AND m.organization_id = NEW.organization_id
                     WHERE u.id = NEW.decided_by
                       AND u.is_active IS TRUE
                       AND (
                           u.is_superuser IS TRUE
                           OR (m.is_active IS TRUE AND m.role IN ('MANAGER', 'OWNER', 'ADMIN'))
                       )
                ) INTO v_actor_allowed;
                IF NOT v_actor_allowed THEN
                    RAISE EXCEPTION 'Coding reviewer must be an active manager or administrator in this tenant'
                        USING ERRCODE = '23514';
                END IF;

                SELECT * INTO v_invoice
                  FROM supplier_invoices
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.invoice_id
                 FOR UPDATE;
                IF NOT FOUND OR v_invoice.status::text <> 'APPROVED'
                   OR NEW.decided_by IN (v_invoice.created_by, v_invoice.approved_by) THEN
                    RAISE EXCEPTION 'Invoice state or reviewer segregation no longer permits this decision'
                        USING ERRCODE = '23514';
                END IF;

                SELECT is_active INTO v_supplier_active
                  FROM suppliers
                 WHERE organization_id = NEW.organization_id
                   AND id = v_invoice.supplier_id;
                IF NOT FOUND OR NOT v_supplier_active THEN
                    RAISE EXCEPTION 'Supplier must remain active for accounting coding'
                        USING ERRCODE = '23514';
                END IF;

                SELECT functional_currency_code INTO v_currency
                  FROM organizations
                 WHERE id = NEW.organization_id
                 FOR UPDATE;
                IF v_currency IS NULL OR v_currency <> NEW.currency_code_snapshot
                   OR v_invoice.currency_code <> NEW.currency_code_snapshot
                   OR v_invoice.subtotal IS DISTINCT FROM NEW.subtotal_snapshot
                   OR v_invoice.tax_amount IS DISTINCT FROM NEW.tax_amount_snapshot
                   OR v_invoice.total_amount IS DISTINCT FROM NEW.total_amount_snapshot THEN
                    RAISE EXCEPTION 'Supplier invoice accounting coding snapshot is no longer current'
                        USING ERRCODE = '23514';
                END IF;

                SELECT is_active INTO v_account_active
                  FROM accounts
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.payable_account_id;
                IF NOT FOUND OR NOT v_account_active THEN
                    RAISE EXCEPTION 'Supplier payable account must remain active in this organization'
                        USING ERRCODE = '23514';
                END IF;

                IF NEW.tax_component_account_id IS NOT NULL THEN
                    SELECT is_active INTO v_account_active
                      FROM accounts
                     WHERE organization_id = NEW.organization_id
                       AND id = NEW.tax_component_account_id;
                    IF NOT FOUND OR NOT v_account_active THEN
                        RAISE EXCEPTION 'Tax component account must remain active in this organization'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;

                IF EXISTS (
                    SELECT 1
                      FROM supplier_invoice_accounting_coding_lines l
                      LEFT JOIN accounts a
                        ON a.organization_id = l.organization_id
                       AND a.id = l.account_id
                     WHERE l.organization_id = NEW.organization_id
                       AND l.coding_id = NEW.id
                       AND a.is_active IS NOT TRUE
                ) THEN
                    RAISE EXCEPTION 'All debit allocation accounts must remain active at coding decision time'
                        USING ERRCODE = '23514';
                END IF;

                RETURN NEW;
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ap_coding_header_guard
        BEFORE INSERT OR UPDATE OR DELETE ON supplier_invoice_accounting_codings
        FOR EACH ROW EXECUTE FUNCTION fip_guard_ap_coding_header();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_invoice_cancel_after_coding()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.status::text = 'APPROVED'
               AND NEW.status::text = 'CANCELLED'
               AND EXISTS (
                   SELECT 1
                     FROM supplier_invoice_accounting_codings
                    WHERE organization_id = OLD.organization_id
                      AND invoice_id = OLD.id
                      AND status IN ('DRAFT', 'APPROVED')
               ) THEN
                RAISE EXCEPTION 'Supplier invoice with active accounting coding cannot be cancelled'
                    USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_supplier_invoice_cancel_after_coding
        BEFORE UPDATE OF status ON supplier_invoices
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_invoice_cancel_after_coding();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_ap_coding_line()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_organization_id text;
            v_coding_id text;
            v_status text;
            v_account_active boolean;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                v_organization_id := OLD.organization_id;
                v_coding_id := OLD.coding_id;
            ELSE
                v_organization_id := NEW.organization_id;
                v_coding_id := NEW.coding_id;
            END IF;

            IF TG_OP = 'UPDATE' AND (
                NEW.organization_id IS DISTINCT FROM OLD.organization_id
                OR NEW.coding_id IS DISTINCT FROM OLD.coding_id
                OR NEW.line_number IS DISTINCT FROM OLD.line_number
                OR NEW.account_id IS DISTINCT FROM OLD.account_id
            ) THEN
                RAISE EXCEPTION 'Coding line identity and account are immutable after creation'
                    USING ERRCODE = '55000';
            END IF;

            SELECT status INTO v_status
              FROM supplier_invoice_accounting_codings
             WHERE organization_id = v_organization_id
               AND id = v_coding_id
             FOR UPDATE;
            IF NOT FOUND OR v_status <> 'DRAFT' THEN
                RAISE EXCEPTION 'Coding lines can only be changed while the coding is DRAFT'
                    USING ERRCODE = '55000';
            END IF;

            IF TG_OP <> 'DELETE' THEN
                SELECT is_active INTO v_account_active
                  FROM accounts
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.account_id
                 FOR SHARE;
                IF NOT FOUND OR NOT v_account_active THEN
                    RAISE EXCEPTION 'Debit allocation account must be active and belong to this organization'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;

            RETURN OLD;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ap_coding_line_guard
        BEFORE INSERT OR UPDATE OR DELETE ON supplier_invoice_accounting_coding_lines
        FOR EACH ROW EXECUTE FUNCTION fip_guard_ap_coding_line();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_assert_ap_coding_subtotal(
            p_organization_id text,
            p_coding_id text
        )
        RETURNS void
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_subtotal numeric(20,2);
            v_line_total numeric(20,2);
            v_line_count bigint;
        BEGIN
            SELECT subtotal_snapshot INTO v_subtotal
              FROM supplier_invoice_accounting_codings
             WHERE organization_id = p_organization_id
               AND id = p_coding_id;
            IF NOT FOUND THEN
                RETURN;
            END IF;

            SELECT count(*), coalesce(sum(amount), 0)
              INTO v_line_count, v_line_total
              FROM supplier_invoice_accounting_coding_lines
             WHERE organization_id = p_organization_id
               AND coding_id = p_coding_id;

            IF v_line_total <> v_subtotal
               OR (v_subtotal = 0 AND v_line_count <> 0)
               OR (v_subtotal > 0 AND v_line_count = 0) THEN
                RAISE EXCEPTION 'Supplier invoice debit allocations must equal the invoice subtotal exactly'
                    USING ERRCODE = '23514';
            END IF;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_check_ap_coding_header_balance()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            PERFORM fip_assert_ap_coding_subtotal(NEW.organization_id, NEW.id);
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_ap_coding_header_balance
        AFTER INSERT OR UPDATE ON supplier_invoice_accounting_codings
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION fip_check_ap_coding_header_balance();
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_check_ap_coding_line_balance()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM fip_assert_ap_coding_subtotal(OLD.organization_id, OLD.coding_id);
            ELSE
                PERFORM fip_assert_ap_coding_subtotal(NEW.organization_id, NEW.coding_id);
            END IF;
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_ap_coding_line_balance
        AFTER INSERT OR UPDATE OR DELETE ON supplier_invoice_accounting_coding_lines
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW EXECUTE FUNCTION fip_check_ap_coding_line_balance();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_invoice_cancel_after_coding ON supplier_invoices")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_supplier_invoice_cancel_after_coding()")
    op.execute("DROP TRIGGER IF EXISTS trg_ap_coding_line_balance ON supplier_invoice_accounting_coding_lines")
    op.execute("DROP TRIGGER IF EXISTS trg_ap_coding_header_balance ON supplier_invoice_accounting_codings")
    op.execute("DROP TRIGGER IF EXISTS trg_ap_coding_line_guard ON supplier_invoice_accounting_coding_lines")
    op.execute("DROP TRIGGER IF EXISTS trg_ap_coding_header_guard ON supplier_invoice_accounting_codings")
    op.execute("DROP FUNCTION IF EXISTS fip_check_ap_coding_line_balance()")
    op.execute("DROP FUNCTION IF EXISTS fip_check_ap_coding_header_balance()")
    op.execute("DROP FUNCTION IF EXISTS fip_assert_ap_coding_subtotal(text, text)")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_ap_coding_line()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_ap_coding_header()")
    op.drop_table("supplier_invoice_accounting_coding_lines")
    op.drop_table("supplier_invoice_accounting_codings")
