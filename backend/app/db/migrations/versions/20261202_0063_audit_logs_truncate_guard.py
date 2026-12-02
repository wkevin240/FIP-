"""Prevent TRUNCATE from bypassing the immutable tenant audit chain.

Revision ID: 20261202_0063
Revises: 20261202_0062
"""

from typing import Sequence, Union

from alembic import op

from app.db.migration_runtime_role import configured_runtime_role_sql


revision: str = "20261202_0063"
down_revision: Union[str, None] = "20261202_0062"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    _, runtime_role_identifier, runtime_role_literal = configured_runtime_role_sql()

    # The audit log is append-only. Row-level UPDATE/DELETE triggers do not
    # fire for TRUNCATE, so close the statement-level path as well.
    op.execute("REVOKE TRUNCATE ON TABLE public.audit_logs FROM PUBLIC")
    op.execute(
        "REVOKE TRUNCATE ON TABLE public.audit_logs FROM "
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
                   'public.audit_logs',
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
                              'public.audit_logs',
                              'TRUNCATE'
                          )
               ) THEN
                RAISE EXCEPTION
                    'Configured API runtime role % retains direct or assumable TRUNCATE privilege on public.audit_logs',
                    v_runtime_role
                    USING ERRCODE = '42501';
            END IF;
        END;
        $fip$;
        """
    )

    op.execute(
        """
        CREATE TRIGGER trg_audit_logs_no_truncate
        BEFORE TRUNCATE ON public.audit_logs
        FOR EACH STATEMENT
        EXECUTE FUNCTION public.fip_audit_logs_append_only();
        """
    )


def downgrade() -> None:
    # TRUNCATE remains revoked: the API only appends and reads audit records.
    op.execute(
        "DROP TRIGGER IF EXISTS trg_audit_logs_no_truncate "
        "ON public.audit_logs"
    )
