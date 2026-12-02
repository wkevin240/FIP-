"""Protect supplier-payment reconciliation evidence from TRUNCATE.

Revision ID: 20261202_0064
Revises: 20261202_0063
"""

from typing import Sequence, Union

from alembic import op

from app.db.migration_runtime_role import configured_runtime_role_sql


revision: str = "20261202_0064"
down_revision: Union[str, None] = "20261202_0063"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    _, runtime_role_identifier, runtime_role_literal = configured_runtime_role_sql()
    table = "public.supplier_payment_bank_reconciliation_events"

    # Row-level UPDATE/DELETE triggers do not fire for TRUNCATE.
    op.execute(f"REVOKE TRUNCATE ON TABLE {table} FROM PUBLIC")
    op.execute(
        f"REVOKE TRUNCATE ON TABLE {table} FROM " + runtime_role_identifier
    )

    # Reject direct, inherited, and assumable membership paths that still
    # expose TRUNCATE to the configured runtime identity.
    op.execute(
        f"""
        DO $fip$
        DECLARE
            v_runtime_role name := {runtime_role_literal}::name;
        BEGIN
            IF has_table_privilege(
                   v_runtime_role,
                   '{table}',
                   'TRUNCATE'
               )
               OR EXISTS (
                   SELECT 1
                     FROM pg_roles AS inherited_role
                    WHERE pg_has_role(
                              v_runtime_role,
                              inherited_role.oid,
                              'MEMBER'
                          )
                      AND has_table_privilege(
                              inherited_role.oid,
                              '{table}',
                              'TRUNCATE'
                          )
               ) THEN
                RAISE EXCEPTION
                    'Configured API runtime role % retains direct or assumable TRUNCATE privilege on {table}',
                    v_runtime_role
                    USING ERRCODE = '42501';
            END IF;
        END;
        $fip$;
        """
    )

    # Reuse the migration-owned append-only rejection function already used
    # by this event stream's UPDATE/DELETE trigger.
    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_bank_reconciliation_events_no_truncate
        BEFORE TRUNCATE ON public.supplier_payment_bank_reconciliation_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION public.reject_supplier_payment_mutation();
        """
    )


def downgrade() -> None:
    # TRUNCATE remains revoked from PUBLIC and the configured runtime role.
    op.execute(
        """
        DROP TRIGGER IF EXISTS
            trg_supplier_payment_bank_reconciliation_events_no_truncate
        ON public.supplier_payment_bank_reconciliation_events
        """
    )
