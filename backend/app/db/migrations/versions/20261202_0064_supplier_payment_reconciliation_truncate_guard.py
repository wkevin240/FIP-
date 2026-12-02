"""Block TRUNCATE on immutable supplier-payment bank reconciliation events.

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

    # The existing row-level UPDATE/DELETE trigger does not fire for
    # TRUNCATE. Keep the supplier-payment reconciliation event history
    # append-only at both the privilege and trigger boundaries.
    op.execute(
        "REVOKE TRUNCATE ON TABLE public.supplier_payment_bank_reconciliation_events "
        "FROM PUBLIC"
    )
    op.execute(
        "REVOKE TRUNCATE ON TABLE public.supplier_payment_bank_reconciliation_events "
        "FROM " + runtime_role_identifier
    )

    # A direct REVOKE does not remove a privilege reachable through a role
    # that the runtime can assume with SET ROLE.
    op.execute(
        f"""
        DO $fip$
        DECLARE
            v_runtime_role name := {runtime_role_literal}::name;
        BEGIN
            IF has_table_privilege(
                   v_runtime_role,
                   'public.supplier_payment_bank_reconciliation_events',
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
                              'public.supplier_payment_bank_reconciliation_events',
                              'TRUNCATE'
                          )
               ) THEN
                RAISE EXCEPTION
                    'Configured API runtime role % retains direct or assumable TRUNCATE privilege on public.supplier_payment_bank_reconciliation_events',
                    v_runtime_role
                    USING ERRCODE = '42501';
            END IF;
        END;
        $fip$;
        """
    )

    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_bank_reconciliation_events_no_truncate
        BEFORE TRUNCATE ON public.supplier_payment_bank_reconciliation_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION public.reject_supplier_payment_mutation();
        """
    )


def downgrade() -> None:
    # Do not re-grant TRUNCATE: the runtime contract remains append/read-only
    # for this historical event stream after a downgrade.
    op.execute(
        "DROP TRIGGER IF EXISTS "
        "trg_supplier_payment_bank_reconciliation_events_no_truncate "
        "ON public.supplier_payment_bank_reconciliation_events"
    )
