"""Add immutable customer receipts and invoice allocation controls.

Revision ID: 20261129_0029
Revises: 20260923_0028
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261129_0029"
down_revision: Union[str, None] = "20260923_0028"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_customer_invoices_org_customer_id",
        "customer_invoices",
        ["organization_id", "id", "customer_id"],
    )
    op.create_check_constraint(
        "ck_customer_invoice_issuer_differs_from_creator",
        "customer_invoices",
        "status = 'DRAFT' OR issued_by <> created_by",
    )

    op.create_table(
        "customer_receipts",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("customer_id", sa.String(), nullable=False),
        sa.Column("receipt_number", sa.String(length=100), nullable=False),
        sa.Column("receipt_date", sa.Date(), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False),
        sa.Column("amount", sa.Numeric(precision=20, scale=2), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.CheckConstraint("btrim(receipt_number) <> ''", name="ck_customer_receipts_number_not_blank"),
        sa.CheckConstraint("currency_code ~ '^[A-Z]{3}$'", name="ck_customer_receipts_currency_canonical"),
        sa.CheckConstraint("amount > 0", name="ck_customer_receipts_amount_positive"),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_customer_receipts_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "customer_id"],
            ["customers.organization_id", "customers.id"],
            name="fk_customer_receipts_organization_customer",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name="fk_customer_receipts_created_by",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "receipt_number",
            name="uq_customer_receipts_organization_number",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            name="uq_customer_receipts_organization_id_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            "customer_id",
            name="uq_customer_receipts_org_customer_id",
        ),
    )
    op.create_index(
        "ix_customer_receipts_org_customer_date",
        "customer_receipts",
        ["organization_id", "customer_id", "receipt_date"],
        unique=False,
    )

    op.create_table(
        "customer_receipt_allocations",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("receipt_id", sa.String(), nullable=False),
        sa.Column("invoice_id", sa.String(), nullable=False),
        sa.Column("customer_id", sa.String(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=20, scale=2), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("idempotency_hash", sa.String(length=64), nullable=False),
        sa.Column("allocated_by", sa.String(), nullable=False),
        sa.Column("allocated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount > 0", name="ck_customer_receipt_allocations_amount_positive"),
        sa.CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name="ck_customer_receipt_allocations_idempotency_key_not_blank",
        ),
        sa.CheckConstraint(
            "idempotency_hash ~ '^[0-9a-f]{64}$'",
            name="ck_customer_receipt_allocations_idempotency_hash_sha256",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "receipt_id", "customer_id"],
            [
                "customer_receipts.organization_id",
                "customer_receipts.id",
                "customer_receipts.customer_id",
            ],
            name="fk_customer_receipt_allocations_receipt_customer",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "invoice_id", "customer_id"],
            [
                "customer_invoices.organization_id",
                "customer_invoices.id",
                "customer_invoices.customer_id",
            ],
            name="fk_customer_receipt_allocations_invoice_customer",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["allocated_by"],
            ["users.id"],
            name="fk_customer_receipt_allocations_allocated_by",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "idempotency_key",
            name="uq_customer_receipt_allocations_org_idempotency",
        ),
    )
    op.create_index(
        "ix_customer_receipt_allocations_org_receipt",
        "customer_receipt_allocations",
        ["organization_id", "receipt_id"],
        unique=False,
    )
    op.create_index(
        "ix_customer_receipt_allocations_org_invoice",
        "customer_receipt_allocations",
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
                RAISE EXCEPTION 'Customer receipt not found for allocation'
                    USING ERRCODE = '23503';
            END IF;

            SELECT total_amount, currency_code, status
              INTO v_invoice_total, v_invoice_currency, v_invoice_status
              FROM customer_invoices
             WHERE organization_id = NEW.organization_id
               AND id = NEW.invoice_id
               AND customer_id = NEW.customer_id
             FOR UPDATE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer invoice not found for allocation'
                    USING ERRCODE = '23503';
            END IF;

            IF v_invoice_status <> 'ISSUED' THEN
                RAISE EXCEPTION 'Only issued customer invoices can receive allocations'
                    USING ERRCODE = '23514';
            END IF;

            IF v_receipt_currency <> v_invoice_currency THEN
                RAISE EXCEPTION 'Receipt and invoice currencies must match'
                    USING ERRCODE = '23514';
            END IF;

            SELECT COALESCE(SUM(amount), 0)
              INTO v_receipt_allocated
              FROM customer_receipt_allocations
             WHERE organization_id = NEW.organization_id
               AND receipt_id = NEW.receipt_id;

            SELECT COALESCE(SUM(amount), 0)
              INTO v_invoice_allocated
              FROM customer_receipt_allocations
             WHERE organization_id = NEW.organization_id
               AND invoice_id = NEW.invoice_id;

            IF v_receipt_allocated + NEW.amount > v_receipt_amount THEN
                RAISE EXCEPTION 'Customer receipt allocation exceeds unapplied receipt amount'
                    USING ERRCODE = '23514';
            END IF;

            IF v_invoice_allocated + NEW.amount > v_invoice_total THEN
                RAISE EXCEPTION 'Customer receipt allocation exceeds invoice outstanding amount'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_receipt_allocation_guard
        BEFORE INSERT ON customer_receipt_allocations
        FOR EACH ROW
        EXECUTE FUNCTION fip_enforce_customer_receipt_allocation();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_reject_customer_receipt_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'Customer receipt source documents are immutable'
                USING ERRCODE = '55000';
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_receipts_immutable
        BEFORE UPDATE OR DELETE ON customer_receipts
        FOR EACH ROW
        EXECUTE FUNCTION fip_reject_customer_receipt_mutation();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_reject_customer_receipt_allocation_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'Customer receipt allocations are immutable'
                USING ERRCODE = '55000';
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_receipt_allocations_immutable
        BEFORE UPDATE OR DELETE ON customer_receipt_allocations
        FOR EACH ROW
        EXECUTE FUNCTION fip_reject_customer_receipt_allocation_mutation();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_protect_issued_customer_invoice()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF OLD.status = 'ISSUED' THEN
                    RAISE EXCEPTION 'Issued customer invoices are immutable'
                        USING ERRCODE = '55000';
                END IF;
                RETURN OLD;
            END IF;

            IF OLD.status = 'ISSUED' AND (
                NEW.organization_id IS DISTINCT FROM OLD.organization_id OR
                NEW.customer_id IS DISTINCT FROM OLD.customer_id OR
                NEW.invoice_number IS DISTINCT FROM OLD.invoice_number OR
                NEW.invoice_date IS DISTINCT FROM OLD.invoice_date OR
                NEW.due_date IS DISTINCT FROM OLD.due_date OR
                NEW.currency_code IS DISTINCT FROM OLD.currency_code OR
                NEW.subtotal IS DISTINCT FROM OLD.subtotal OR
                NEW.tax_amount IS DISTINCT FROM OLD.tax_amount OR
                NEW.total_amount IS DISTINCT FROM OLD.total_amount OR
                NEW.status IS DISTINCT FROM OLD.status OR
                NEW.issued_by IS DISTINCT FROM OLD.issued_by OR
                NEW.issued_at IS DISTINCT FROM OLD.issued_at OR
                NEW.created_by IS DISTINCT FROM OLD.created_by
            ) THEN
                RAISE EXCEPTION 'Issued customer invoices are immutable'
                    USING ERRCODE = '55000';
            END IF;

            IF OLD.status = 'DRAFT' AND NEW.status = 'ISSUED' AND (
                NEW.organization_id IS DISTINCT FROM OLD.organization_id OR
                NEW.customer_id IS DISTINCT FROM OLD.customer_id OR
                NEW.invoice_number IS DISTINCT FROM OLD.invoice_number OR
                NEW.invoice_date IS DISTINCT FROM OLD.invoice_date OR
                NEW.due_date IS DISTINCT FROM OLD.due_date OR
                NEW.currency_code IS DISTINCT FROM OLD.currency_code OR
                NEW.subtotal IS DISTINCT FROM OLD.subtotal OR
                NEW.tax_amount IS DISTINCT FROM OLD.tax_amount OR
                NEW.total_amount IS DISTINCT FROM OLD.total_amount OR
                NEW.created_by IS DISTINCT FROM OLD.created_by
            ) THEN
                RAISE EXCEPTION 'Invoice source fields cannot change during issuance'
                    USING ERRCODE = '55000';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_invoices_issued_immutable
        BEFORE UPDATE OR DELETE ON customer_invoices
        FOR EACH ROW
        EXECUTE FUNCTION fip_protect_issued_customer_invoice();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_customer_invoices_issued_immutable ON customer_invoices")
    op.execute("DROP FUNCTION IF EXISTS fip_protect_issued_customer_invoice()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_customer_receipt_allocations_immutable ON customer_receipt_allocations"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_reject_customer_receipt_allocation_mutation()")
    op.execute("DROP TRIGGER IF EXISTS trg_customer_receipts_immutable ON customer_receipts")
    op.execute("DROP FUNCTION IF EXISTS fip_reject_customer_receipt_mutation()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_customer_receipt_allocation_guard ON customer_receipt_allocations"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_enforce_customer_receipt_allocation()")

    op.drop_index("ix_customer_receipt_allocations_org_invoice", table_name="customer_receipt_allocations")
    op.drop_index("ix_customer_receipt_allocations_org_receipt", table_name="customer_receipt_allocations")
    op.drop_table("customer_receipt_allocations")
    op.drop_index("ix_customer_receipts_org_customer_date", table_name="customer_receipts")
    op.drop_table("customer_receipts")
    op.drop_constraint("ck_customer_invoice_issuer_differs_from_creator", "customer_invoices", type_="check")
    op.drop_constraint("uq_customer_invoices_org_customer_id", "customer_invoices", type_="unique")
