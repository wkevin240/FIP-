"""Prevent TRUNCATE from bypassing immutable ledger postings.

Revision ID: 20261202_0062
Revises: 20261202_0061
"""

from typing import Sequence, Union

from alembic import op

from app.db.migration_runtime_role import configured_runtime_role_sql


revision: str = "20261202_0062"
down_revision: Union[str, None] = "20261202_0061"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    _, runtime_role_identifier, runtime_role_literal = configured_runtime_role_sql()

    # Row-level UPDATE/DELETE triggers do not fire for TRUNCATE. Remove the
    # privilege from PUBLIC and the configured API identity before adding a
    # statement-level database guard.
    op.execute("REVOKE TRUNCATE ON TABLE public.ledger_postings FROM PUBLIC")
    op.execute(
        "REVOKE TRUNCATE ON TABLE public.ledger_postings FROM "
        + runtime_role_identifier
    )

    # A direct REVOKE is insufficient when the runtime can SET ROLE to a
    # nested role that still owns TRUNCATE. Reject every direct/transitive
    # membership path that exposes this privilege.
    op.execute(
        f"""
        DO $fip$
        DECLARE
            v_runtime_role name := {runtime_role_literal}::name;
        BEGIN
            IF has_table_privilege(
                   v_runtime_role,
                   'public.ledger_postings',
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
                              'public.ledger_postings',
                              'TRUNCATE'
                          )
               ) THEN
                RAISE EXCEPTION
                    'Configured API runtime role % retains direct or assumable TRUNCATE privilege on public.ledger_postings',
                    v_runtime_role
                    USING ERRCODE = '42501';
            END IF;
        END;
        $fip$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.fip_reject_ledger_postings_truncate()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $fip$
        BEGIN
            RAISE EXCEPTION
                'TRUNCATE is not allowed on immutable ledger postings'
                USING ERRCODE = '55000';
        END;
        $fip$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ledger_postings_no_truncate
        BEFORE TRUNCATE ON public.ledger_postings
        FOR EACH STATEMENT
        EXECUTE FUNCTION public.fip_reject_ledger_postings_truncate();
        """
    )


def downgrade() -> None:
    # TRUNCATE remains revoked: the API never needs this privilege.
    op.execute(
        "DROP TRIGGER IF EXISTS trg_ledger_postings_no_truncate "
        "ON public.ledger_postings"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS public.fip_reject_ledger_postings_truncate()"
    )
