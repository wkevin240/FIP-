"""Add append-only supplier payments, allocations and reversals.

Revision ID: 20261129_ap_0035
Revises: 20260916_0034
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261129_ap_0035"
down_revision: Union[str, None] = "20260916_0034"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_supplier_invoice_organization_id_id",
        "supplier_invoices",
        ["organization_id", "id"],
    )
    op.create_table(
        "supplier_payments",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("supplier_id", sa.String(), nullable=False),
        sa.Column("payment_reference", sa.String(128), nullable=False),
        sa.Column("payment_date", sa.Date(), nullable=False),
        sa.Column("currency_code", sa.String(3), nullable=False),
        sa.Column("amount", sa.Numeric(20, 2), nullable=False),
        sa.Column("payment_method", sa.String(32), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.CheckConstraint("amount > 0", name="ck_supplier_payment_amount_positive"),
        sa.CheckConstraint(
            "payment_method IN ('BANK_TRANSFER','CASH','CHEQUE','MOBILE_MONEY','OTHER')",
            name="ck_supplier_payment_method",
        ),
        sa.CheckConstraint("btrim(payment_reference) <> ''", name="ck_supplier_payment_reference_not_blank"),
        sa.CheckConstraint("currency_code ~ '^[A-Z]{3}$'", name="ck_supplier_payment_currency_code_canonical"),
        sa.CheckConstraint("btrim(idempotency_key) <> ''", name="ck_supplier_payment_idempotency_not_blank"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["organization_id", "supplier_id"],
            ["suppliers.organization_id", "suppliers.id"],
            name="fk_supplier_payment_supplier_same_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "id", name="uq_supplier_payment_organization_id_id"),
        sa.UniqueConstraint(
            "organization_id", "supplier_id", "payment_reference",
            name="uq_supplier_payment_org_supplier_reference",
        ),
        sa.UniqueConstraint(
            "organization_id", "idempotency_key",
            name="uq_supplier_payment_org_idempotency",
        ),
    )
    op.create_index("ix_supplier_payments_organization_id", "supplier_payments", ["organization_id"])
    op.create_index("ix_supplier_payments_supplier_id", "supplier_payments", ["supplier_id"])
    op.create_index("ix_supplier_payments_payment_date", "supplier_payments", ["payment_date"])
    op.create_index("ix_supplier_payments_created_by", "supplier_payments", ["created_by"])
    op.create_index(
        "ix_supplier_payments_organization_date",
        "supplier_payments",
        ["organization_id", "payment_date"],
    )

    op.create_table(
        "supplier_payment_allocations",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("payment_id", sa.String(), nullable=False),
        sa.Column("invoice_id", sa.String(), nullable=False),
        sa.Column("supplier_id", sa.String(), nullable=False),
        sa.Column("amount", sa.Numeric(20, 2), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.CheckConstraint("amount > 0", name="ck_supplier_payment_allocation_amount_positive"),
        sa.CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name="ck_supplier_payment_allocation_idempotency_not_blank",
        ),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["organization_id", "payment_id"],
            ["supplier_payments.organization_id", "supplier_payments.id"],
            name="fk_supplier_payment_allocation_payment_same_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "invoice_id"],
            ["supplier_invoices.organization_id", "supplier_invoices.id"],
            name="fk_supplier_payment_allocation_invoice_same_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "supplier_id"],
            ["suppliers.organization_id", "suppliers.id"],
            name="fk_supplier_payment_allocation_supplier_same_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "payment_id", "invoice_id",
            name="uq_supplier_payment_allocation_pair",
        ),
        sa.UniqueConstraint(
            "organization_id", "idempotency_key",
            name="uq_supplier_payment_allocation_org_idempotency",
        ),
    )
    op.create_index("ix_supplier_payment_allocations_organization_id", "supplier_payment_allocations", ["organization_id"])
    op.create_index("ix_supplier_payment_allocations_payment_id", "supplier_payment_allocations", ["payment_id"])
    op.create_index("ix_supplier_payment_allocations_invoice_id", "supplier_payment_allocations", ["invoice_id"])
    op.create_index("ix_supplier_payment_allocations_supplier_id", "supplier_payment_allocations", ["supplier_id"])
    op.create_index(
        "ix_supplier_payment_allocations_organization_invoice",
        "supplier_payment_allocations",
        ["organization_id", "invoice_id"],
    )
    op.create_index(
        "ix_supplier_payment_allocations_organization_payment",
        "supplier_payment_allocations",
        ["organization_id", "payment_id"],
    )

    op.create_table(
        "supplier_payment_reversals",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("payment_id", sa.String(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("reversed_by", sa.String(), nullable=False),
        sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("btrim(reason) <> ''", name="ck_supplier_payment_reversal_reason_not_blank"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["organization_id", "payment_id"],
            ["supplier_payments.organization_id", "supplier_payments.id"],
            name="fk_supplier_payment_reversal_payment_same_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["reversed_by"], ["users.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "payment_id",
            name="uq_supplier_payment_reversal_payment",
        ),
    )
    op.create_index("ix_supplier_payment_reversals_organization_id", "supplier_payment_reversals", ["organization_id"])
    op.create_index("ix_supplier_payment_reversals_payment_id", "supplier_payment_reversals", ["payment_id"])

    op.execute("""
        CREATE OR REPLACE FUNCTION enforce_supplier_payment_active_supplier()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE supplier_active boolean;
        BEGIN
            SELECT is_active INTO supplier_active
            FROM suppliers
            WHERE organization_id = NEW.organization_id AND id = NEW.supplier_id
            FOR UPDATE;
            IF NOT FOUND OR supplier_active IS NOT TRUE THEN
                RAISE EXCEPTION 'supplier payment requires an active supplier'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_payment_active_supplier
        BEFORE INSERT ON supplier_payments
        FOR EACH ROW EXECUTE FUNCTION enforce_supplier_payment_active_supplier();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION enforce_supplier_payment_allocation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            payment_row record;
            invoice_row record;
            payment_allocated numeric(20,2);
            invoice_allocated numeric(20,2);
        BEGIN
            SELECT supplier_id, payment_date, currency_code, amount
              INTO payment_row
            FROM supplier_payments
            WHERE organization_id = NEW.organization_id AND id = NEW.payment_id
            FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'supplier payment not found' USING ERRCODE = '23503';
            END IF;
            IF EXISTS (
                SELECT 1 FROM supplier_payment_reversals
                WHERE organization_id = NEW.organization_id AND payment_id = NEW.payment_id
            ) THEN
                RAISE EXCEPTION 'reversed supplier payment cannot be allocated'
                    USING ERRCODE = '23514';
            END IF;

            SELECT supplier_id, invoice_date, currency_code, total_amount, status
              INTO invoice_row
            FROM supplier_invoices
            WHERE organization_id = NEW.organization_id AND id = NEW.invoice_id
            FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'supplier invoice not found' USING ERRCODE = '23503';
            END IF;
            IF invoice_row.status::text <> 'APPROVED' THEN
                RAISE EXCEPTION 'only approved supplier invoices can receive allocations'
                    USING ERRCODE = '23514';
            END IF;
            IF payment_row.supplier_id IS DISTINCT FROM invoice_row.supplier_id
               OR NEW.supplier_id IS DISTINCT FROM invoice_row.supplier_id THEN
                RAISE EXCEPTION 'supplier payment and invoice suppliers differ'
                    USING ERRCODE = '23514';
            END IF;
            IF payment_row.currency_code IS DISTINCT FROM invoice_row.currency_code THEN
                RAISE EXCEPTION 'supplier payment and invoice currencies differ'
                    USING ERRCODE = '23514';
            END IF;
            IF payment_row.payment_date < invoice_row.invoice_date THEN
                RAISE EXCEPTION 'payment date precedes supplier invoice date'
                    USING ERRCODE = '23514';
            END IF;

            SELECT COALESCE(SUM(amount), 0) INTO payment_allocated
            FROM supplier_payment_allocations
            WHERE organization_id = NEW.organization_id AND payment_id = NEW.payment_id;
            IF payment_allocated + NEW.amount > payment_row.amount THEN
                RAISE EXCEPTION 'allocation exceeds remaining supplier payment amount'
                    USING ERRCODE = '23514';
            END IF;

            SELECT COALESCE(SUM(a.amount), 0) INTO invoice_allocated
            FROM supplier_payment_allocations a
            JOIN supplier_payments p
              ON p.organization_id = a.organization_id AND p.id = a.payment_id
            LEFT JOIN supplier_payment_reversals r
              ON r.organization_id = p.organization_id AND r.payment_id = p.id
            WHERE a.organization_id = NEW.organization_id
              AND a.invoice_id = NEW.invoice_id AND r.id IS NULL;
            IF invoice_allocated + NEW.amount > invoice_row.total_amount THEN
                RAISE EXCEPTION 'allocation exceeds supplier invoice outstanding amount'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_payment_allocation_invariants
        BEFORE INSERT ON supplier_payment_allocations
        FOR EACH ROW EXECUTE FUNCTION enforce_supplier_payment_allocation();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION enforce_supplier_payment_reversal()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE payment_creator text;
        BEGIN
            SELECT created_by INTO payment_creator
            FROM supplier_payments
            WHERE organization_id = NEW.organization_id AND id = NEW.payment_id
            FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'supplier payment not found' USING ERRCODE = '23503';
            END IF;
            IF payment_creator = NEW.reversed_by THEN
                RAISE EXCEPTION 'payment creator cannot reverse the same payment'
                    USING ERRCODE = '42501';
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_payment_reversal_separation
        BEFORE INSERT ON supplier_payment_reversals
        FOR EACH ROW EXECUTE FUNCTION enforce_supplier_payment_reversal();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION reject_supplier_payment_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = '55000';
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_payments_append_only
        BEFORE UPDATE OR DELETE ON supplier_payments
        FOR EACH ROW EXECUTE FUNCTION reject_supplier_payment_mutation();
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_payment_allocations_append_only
        BEFORE UPDATE OR DELETE ON supplier_payment_allocations
        FOR EACH ROW EXECUTE FUNCTION reject_supplier_payment_mutation();
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_payment_reversals_append_only
        BEFORE UPDATE OR DELETE ON supplier_payment_reversals
        FOR EACH ROW EXECUTE FUNCTION reject_supplier_payment_mutation();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION enforce_supplier_invoice_payment_invariants()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            has_payment_history boolean;
            has_active_allocations boolean;
        BEGIN
            SELECT EXISTS (
                SELECT 1 FROM supplier_payment_allocations
                WHERE organization_id = OLD.organization_id AND invoice_id = OLD.id
            ) INTO has_payment_history;
            IF has_payment_history THEN
                IF NEW.supplier_id IS DISTINCT FROM OLD.supplier_id
                   OR NEW.currency_code IS DISTINCT FROM OLD.currency_code
                   OR NEW.total_amount IS DISTINCT FROM OLD.total_amount
                   OR NEW.invoice_date IS DISTINCT FROM OLD.invoice_date
                   OR NEW.due_date IS DISTINCT FROM OLD.due_date THEN
                    RAISE EXCEPTION 'supplier invoice financial identity cannot change after payment allocation history'
                        USING ERRCODE = '55000';
                END IF;
                IF NEW.status::text = 'DRAFT' THEN
                    RAISE EXCEPTION 'supplier invoice cannot return to draft after payment allocation history'
                        USING ERRCODE = '55000';
                END IF;
            END IF;

            IF NEW.status::text = 'CANCELLED' AND OLD.status::text <> 'CANCELLED' THEN
                SELECT EXISTS (
                    SELECT 1
                    FROM supplier_payment_allocations a
                    JOIN supplier_payments p
                      ON p.organization_id = a.organization_id AND p.id = a.payment_id
                    LEFT JOIN supplier_payment_reversals r
                      ON r.organization_id = p.organization_id AND r.payment_id = p.id
                    WHERE a.organization_id = OLD.organization_id
                      AND a.invoice_id = OLD.id AND r.id IS NULL
                ) INTO has_active_allocations;
                IF has_active_allocations THEN
                    RAISE EXCEPTION 'supplier invoice with active payment allocations cannot be cancelled'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_supplier_invoice_payment_invariants
        BEFORE UPDATE OF status, supplier_id, currency_code, total_amount, invoice_date, due_date
        ON supplier_invoices
        FOR EACH ROW EXECUTE FUNCTION enforce_supplier_invoice_payment_invariants();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_invoice_payment_invariants ON supplier_invoices")
    op.execute("DROP FUNCTION IF EXISTS enforce_supplier_invoice_payment_invariants()")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payment_reversals_append_only ON supplier_payment_reversals")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payment_allocations_append_only ON supplier_payment_allocations")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payments_append_only ON supplier_payments")
    op.execute("DROP FUNCTION IF EXISTS reject_supplier_payment_mutation()")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payment_reversal_separation ON supplier_payment_reversals")
    op.execute("DROP FUNCTION IF EXISTS enforce_supplier_payment_reversal()")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payment_allocation_invariants ON supplier_payment_allocations")
    op.execute("DROP FUNCTION IF EXISTS enforce_supplier_payment_allocation()")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payment_active_supplier ON supplier_payments")
    op.execute("DROP FUNCTION IF EXISTS enforce_supplier_payment_active_supplier()")
    op.drop_index("ix_supplier_payment_reversals_payment_id", table_name="supplier_payment_reversals")
    op.drop_index("ix_supplier_payment_reversals_organization_id", table_name="supplier_payment_reversals")
    op.drop_table("supplier_payment_reversals")
    op.drop_index("ix_supplier_payment_allocations_organization_payment", table_name="supplier_payment_allocations")
    op.drop_index("ix_supplier_payment_allocations_organization_invoice", table_name="supplier_payment_allocations")
    op.drop_index("ix_supplier_payment_allocations_supplier_id", table_name="supplier_payment_allocations")
    op.drop_index("ix_supplier_payment_allocations_invoice_id", table_name="supplier_payment_allocations")
    op.drop_index("ix_supplier_payment_allocations_payment_id", table_name="supplier_payment_allocations")
    op.drop_index("ix_supplier_payment_allocations_organization_id", table_name="supplier_payment_allocations")
    op.drop_table("supplier_payment_allocations")
    op.drop_index("ix_supplier_payments_organization_date", table_name="supplier_payments")
    op.drop_index("ix_supplier_payments_created_by", table_name="supplier_payments")
    op.drop_index("ix_supplier_payments_payment_date", table_name="supplier_payments")
    op.drop_index("ix_supplier_payments_supplier_id", table_name="supplier_payments")
    op.drop_index("ix_supplier_payments_organization_id", table_name="supplier_payments")
    op.drop_table("supplier_payments")
    op.drop_constraint("uq_supplier_invoice_organization_id_id", "supplier_invoices", type_="unique")
