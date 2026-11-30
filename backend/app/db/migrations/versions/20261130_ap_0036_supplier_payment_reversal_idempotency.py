"""Require idempotency keys for new supplier payment reversals.

Revision ID: 20261130_ap_0036
Revises: 20261129_ap_0035
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261130_ap_0036"
down_revision: Union[str, None] = "20261129_ap_0035"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Keep historical reversal rows NULL: no request key can be reconstructed
    # safely for operations that predate this contract.
    op.add_column(
        "supplier_payment_reversals",
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
    )
    op.create_unique_constraint(
        "uq_supplier_payment_reversal_org_idempotency",
        "supplier_payment_reversals",
        ["organization_id", "idempotency_key"],
    )
    op.create_check_constraint(
        "ck_supplier_payment_reversal_idempotency_not_blank",
        "supplier_payment_reversals",
        "idempotency_key IS NULL OR btrim(idempotency_key) <> ''",
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_supplier_payment_reversal_idempotency()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.idempotency_key IS NULL OR btrim(NEW.idempotency_key) = '' THEN
                RAISE EXCEPTION 'supplier payment reversal requires a nonblank idempotency key'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_reversal_idempotency_required
        BEFORE INSERT ON supplier_payment_reversals
        FOR EACH ROW EXECUTE FUNCTION enforce_supplier_payment_reversal_idempotency();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_supplier_payment_reversal_idempotency_required "
        "ON supplier_payment_reversals"
    )
    op.execute("DROP FUNCTION IF EXISTS enforce_supplier_payment_reversal_idempotency()")
    op.drop_constraint(
        "ck_supplier_payment_reversal_idempotency_not_blank",
        "supplier_payment_reversals",
        type_="check",
    )
    op.drop_constraint(
        "uq_supplier_payment_reversal_org_idempotency",
        "supplier_payment_reversals",
        type_="unique",
    )
    op.drop_column("supplier_payment_reversals", "idempotency_key")
