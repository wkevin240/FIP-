"""Add append-only reversals for customer receipt allocations.

Revision ID: 20261129_0030
Revises: 20261129_0029
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261129_0030"
down_revision: Union[str, None] = "20261129_0029"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_customer_receipt_allocations_organization_id",
        "customer_receipt_allocations",
        ["organization_id", "id"],
    )
    op.create_table(
        "customer_receipt_allocation_reversals",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("allocation_id", sa.String(), nullable=False),
        sa.Column("receipt_id", sa.String(), nullable=False),
        sa.Column("invoice_id", sa.String(), nullable=False),
        sa.Column("customer_id", sa.String(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=20, scale=2), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=False),
        sa.Column("reversed_by", sa.String(), nullable=False),
        sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount > 0", name="ck_customer_receipt_allocation_reversals_amount_positive"),
        sa.CheckConstraint("btrim(reason) <> ''", name="ck_customer_receipt_allocation_reversals_reason_not_blank"),
        sa.ForeignKeyConstraint(
            ["organization_id", "allocation_id"],
            ["customer_receipt_allocations.organization_id", "customer_receipt_allocations.id"],
            name="fk_customer_receipt_allocation_reversals_allocation",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "receipt_id", "customer_id"],
            ["customer_receipts.organization_id", "customer_receipts.id", "customer_receipts.customer_id"],
            name="fk_customer_receipt_allocation_reversals_receipt_customer",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "invoice_id", "customer_id"],
            ["customer_invoices.organization_id", "customer_invoices.id", "customer_invoices.customer_id"],
            name="fk_customer_receipt_allocation_reversals_invoice_customer",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reversed_by"], ["users.id"],
            name="fk_customer_receipt_allocation_reversals_reversed_by",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "allocation_id",
            name="uq_customer_receipt_allocation_reversals_org_allocation",
        ),
    )
    op.create_index(
        "ix_customer_receipt_allocation_reversals_org_receipt",
        "customer_receipt_allocation_reversals",
        ["organization_id", "receipt_id"],
        unique=False,
    )
    op.create_index(
        "ix_customer_receipt_allocation_reversals_org_invoice",
        "customer_receipt_allocation_reversals",
        ["organization_id", "invoice_id"],
        unique=False,
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_enforce_customer_receipt_allocation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_receipt_amount numeric(20, 2);
            v_receipt_currency varchar(3);
            v_invoice_total numeric(20, 2);
            v_invoice_currency varchar(3);
            v_invoice_status varchar(16);
            v_receipt_allocated numeric(20, 2);
            v_invoice_allocated numeric(20, 2);
        BEGIN
            SELECT amount, currency_code
              INTO v_receipt_amount, v_receipt_currency
              FROM customer_receipts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.receipt_id
               AND customer_id = NEW.customer_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer receipt not found for allocation' USING ERRCODE = '23503';
            END IF;

            SELECT total_amount, currency_code, status
              INTO v_invoice_total, v_invoice_currency, v_invoice_status
              FROM customer_invoices
             WHERE organization_id = NEW.organization_id
               AND id = NEW.invoice_id
               AND customer_id = NEW.customer_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer invoice not found for allocation' USING ERRCODE = '23503';
            END IF;

            IF v_invoice_status <> 'ISSUED' THEN
                RAISE EXCEPTION 'Only issued customer invoices can receive allocations' USING ERRCODE = '23514';
            END IF;
            IF v_receipt_currency <> v_invoice_currency THEN
                RAISE EXCEPTION 'Receipt and invoice currencies must match' USING ERRCODE = '23514';
            END IF;

            SELECT COALESCE(SUM(a.amount), 0)
              INTO v_receipt_allocated
              FROM customer_receipt_allocations AS a
             WHERE a.organization_id = NEW.organization_id
               AND a.receipt_id = NEW.receipt_id
               AND NOT EXISTS (
                   SELECT 1 FROM customer_receipt_allocation_reversals AS r
                    WHERE r.organization_id = a.organization_id AND r.allocation_id = a.id
               );

            SELECT COALESCE(SUM(a.amount), 0)
              INTO v_invoice_allocated
              FROM customer_receipt_allocations AS a
             WHERE a.organization_id = NEW.organization_id
               AND a.invoice_id = NEW.invoice_id
               AND NOT EXISTS (
                   SELECT 1 FROM customer_receipt_allocation_reversals AS r
                    WHERE r.organization_id = a.organization_id AND r.allocation_id = a.id
               );

            IF v_receipt_allocated + NEW.amount > v_receipt_amount THEN
                RAISE EXCEPTION 'Customer receipt allocation exceeds unapplied receipt amount' USING ERRCODE = '23514';
            END IF;
            IF v_invoice_allocated + NEW.amount > v_invoice_total THEN
                RAISE EXCEPTION 'Customer receipt allocation exceeds invoice outstanding amount' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_enforce_customer_receipt_allocation_reversal()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_allocation_amount numeric(20, 2);
            v_allocation_actor varchar;
        BEGIN
            PERFORM 1
              FROM customer_receipts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.receipt_id
               AND customer_id = NEW.customer_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer receipt not found for allocation reversal' USING ERRCODE = '23503';
            END IF;

            PERFORM 1
              FROM customer_invoices
             WHERE organization_id = NEW.organization_id
               AND id = NEW.invoice_id
               AND customer_id = NEW.customer_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer invoice not found for allocation reversal' USING ERRCODE = '23503';
            END IF;

            SELECT amount, allocated_by
              INTO v_allocation_amount, v_allocation_actor
              FROM customer_receipt_allocations
             WHERE organization_id = NEW.organization_id
               AND id = NEW.allocation_id
               AND receipt_id = NEW.receipt_id
               AND invoice_id = NEW.invoice_id
               AND customer_id = NEW.customer_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer receipt allocation not found for reversal' USING ERRCODE = '23503';
            END IF;

            IF NEW.amount IS DISTINCT FROM v_allocation_amount THEN
                RAISE EXCEPTION 'Allocation reversal must equal the original allocation amount' USING ERRCODE = '23514';
            END IF;
            IF NEW.reversed_by = v_allocation_actor THEN
                RAISE EXCEPTION 'Allocation creator cannot reverse the same allocation' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_receipt_allocation_reversal_guard
        BEFORE INSERT ON customer_receipt_allocation_reversals
        FOR EACH ROW EXECUTE FUNCTION fip_enforce_customer_receipt_allocation_reversal();
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_reject_customer_receipt_allocation_reversal_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'Customer receipt allocation reversals are immutable' USING ERRCODE = '55000';
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_receipt_allocation_reversals_immutable
        BEFORE UPDATE OR DELETE ON customer_receipt_allocation_reversals
        FOR EACH ROW EXECUTE FUNCTION fip_reject_customer_receipt_allocation_reversal_mutation();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_customer_receipt_allocation_reversals_immutable "
        "ON customer_receipt_allocation_reversals"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_reject_customer_receipt_allocation_reversal_mutation()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_customer_receipt_allocation_reversal_guard "
        "ON customer_receipt_allocation_reversals"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_enforce_customer_receipt_allocation_reversal()")
    op.drop_index(
        "ix_customer_receipt_allocation_reversals_org_invoice",
        table_name="customer_receipt_allocation_reversals",
    )
    op.drop_index(
        "ix_customer_receipt_allocation_reversals_org_receipt",
        table_name="customer_receipt_allocation_reversals",
    )
    op.drop_table("customer_receipt_allocation_reversals")

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_enforce_customer_receipt_allocation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_receipt_amount numeric(20, 2);
            v_receipt_currency varchar(3);
            v_invoice_total numeric(20, 2);
            v_invoice_currency varchar(3);
            v_invoice_status varchar(16);
            v_receipt_allocated numeric(20, 2);
            v_invoice_allocated numeric(20, 2);
        BEGIN
            SELECT amount, currency_code
              INTO v_receipt_amount, v_receipt_currency
              FROM customer_receipts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.receipt_id
               AND customer_id = NEW.customer_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer receipt not found for allocation' USING ERRCODE = '23503';
            END IF;

            SELECT total_amount, currency_code, status
              INTO v_invoice_total, v_invoice_currency, v_invoice_status
              FROM customer_invoices
             WHERE organization_id = NEW.organization_id
               AND id = NEW.invoice_id
               AND customer_id = NEW.customer_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer invoice not found for allocation' USING ERRCODE = '23503';
            END IF;

            IF v_invoice_status <> 'ISSUED' THEN
                RAISE EXCEPTION 'Only issued customer invoices can receive allocations' USING ERRCODE = '23514';
            END IF;
            IF v_receipt_currency <> v_invoice_currency THEN
                RAISE EXCEPTION 'Receipt and invoice currencies must match' USING ERRCODE = '23514';
            END IF;

            SELECT COALESCE(SUM(amount), 0)
              INTO v_receipt_allocated
              FROM customer_receipt_allocations
             WHERE organization_id = NEW.organization_id AND receipt_id = NEW.receipt_id;
            SELECT COALESCE(SUM(amount), 0)
              INTO v_invoice_allocated
              FROM customer_receipt_allocations
             WHERE organization_id = NEW.organization_id AND invoice_id = NEW.invoice_id;

            IF v_receipt_allocated + NEW.amount > v_receipt_amount THEN
                RAISE EXCEPTION 'Customer receipt allocation exceeds unapplied receipt amount' USING ERRCODE = '23514';
            END IF;
            IF v_invoice_allocated + NEW.amount > v_invoice_total THEN
                RAISE EXCEPTION 'Customer receipt allocation exceeds invoice outstanding amount' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.drop_constraint(
        "uq_customer_receipt_allocations_organization_id",
        "customer_receipt_allocations",
        type_="unique",
    )
