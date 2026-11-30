"""Snapshot supplier identity on new supplier payment records.

Revision ID: 20261130_ap_0037
Revises: 20261130_ap_0036
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261130_ap_0037"
down_revision: Union[str, None] = "20261130_ap_0036"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Existing payments remain NULL: the supplier master may already have
    # changed, so backfilling it would manufacture historical identity.
    op.add_column(
        "supplier_payments",
        sa.Column("supplier_code_snapshot", sa.String(length=50), nullable=True),
    )
    op.add_column(
        "supplier_payments",
        sa.Column("supplier_name_snapshot", sa.String(length=255), nullable=True),
    )
    op.create_check_constraint(
        "ck_supplier_payment_identity_snapshot_pair",
        "supplier_payments",
        "(supplier_code_snapshot IS NULL AND supplier_name_snapshot IS NULL) OR "
        "(supplier_code_snapshot IS NOT NULL AND length(trim(supplier_code_snapshot)) > 0 "
        "AND supplier_name_snapshot IS NOT NULL AND length(trim(supplier_name_snapshot)) > 0)",
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.snapshot_supplier_payment_identity()
        RETURNS trigger
        LANGUAGE plpgsql
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            supplier_code_value varchar(50);
            supplier_name_value varchar(255);
        BEGIN
            SELECT code, legal_name
              INTO supplier_code_value, supplier_name_value
              FROM public.suppliers
             WHERE organization_id = NEW.organization_id
               AND id = NEW.supplier_id
             FOR UPDATE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'supplier payment requires an existing supplier'
                    USING ERRCODE = '23503';
            END IF;

            -- Never trust a caller-provided snapshot. Capture the locked
            -- supplier-master values at the exact payment insert boundary.
            NEW.supplier_code_snapshot := supplier_code_value;
            NEW.supplier_name_snapshot := supplier_name_value;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_identity_snapshot
        BEFORE INSERT ON public.supplier_payments
        FOR EACH ROW
        EXECUTE FUNCTION public.snapshot_supplier_payment_identity();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_supplier_payment_identity_snapshot "
        "ON public.supplier_payments"
    )
    op.execute("DROP FUNCTION IF EXISTS public.snapshot_supplier_payment_identity()")
    op.drop_constraint(
        "ck_supplier_payment_identity_snapshot_pair",
        "supplier_payments",
        type_="check",
    )
    op.drop_column("supplier_payments", "supplier_name_snapshot")
    op.drop_column("supplier_payments", "supplier_code_snapshot")
