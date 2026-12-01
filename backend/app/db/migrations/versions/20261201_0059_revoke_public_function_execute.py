"""Remove PUBLIC EXECUTE defaults and explicitly grant trigger helpers to runtime.

Revision ID: 20261201_0059
Revises: 20261201_0058

This is a monotonic security migration. Downgrade deliberately preserves the
least-privilege function ACLs instead of restoring PUBLIC EXECUTE.
"""

from typing import Sequence, Union

from alembic import op
from sqlalchemy import literal


revision: str = "20261201_0059"
down_revision: Union[str, None] = "20261201_0058"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# These non-trigger helpers are called from invoker-context trigger functions.
# PostgreSQL checks EXECUTE for nested function calls under the effective
# invoker. Trigger entry points are revoked from PUBLIC separately; they are
# created and attached by the migration owner, not called directly by the API.
_RUNTIME_TRIGGER_HELPERS = (
    "public.fip_assert_active_organization_actor(character varying, character varying)",
    "public.fip_assert_ap_coding_subtotal(text, text)",
    "public.fip_lock_open_periods_for_dates(text, date[])",
    "public.fip_touch_fiscal_period_source_revisions(text, text[])",
    "public.fip_period_ledger_gate_passed(text, text)",
    "public.fip_assert_journal_reversal_pair_integrity(text, text)",
    "public.fip_assert_journal_ledger_postings_match(text, text)",
)


def _configured_runtime_role() -> tuple[str, str, str]:
    """Return the configured runtime role as a safely quoted SQL identifier/literal."""
    runtime_role = op.get_context().config.attributes.get("fip_runtime_role")
    if not isinstance(runtime_role, str) or not runtime_role or runtime_role != runtime_role.strip():
        raise RuntimeError(
            "Alembic must receive the configured API role through POSTGRES_USER"
        )

    dialect = op.get_bind().dialect
    identifier = dialect.identifier_preparer.quote(runtime_role)
    role_literal = str(
        literal(runtime_role).compile(
            dialect=dialect,
            compile_kwargs={"literal_binds": True},
        )
    )
    return runtime_role, identifier, role_literal


def _assert_dedicated_migration_identity(runtime_role_literal: str) -> None:
    op.execute(
        f"""
        DO $fip$
        DECLARE
            v_migration_role record;
            v_runtime_role record;
            v_runtime_role_name text := {runtime_role_literal};
        BEGIN
            SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
                   rolreplication, rolbypassrls
              INTO v_migration_role
              FROM pg_roles
             WHERE rolname = current_user;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Current migration role was not found'
                    USING ERRCODE = '42501';
            END IF;

            IF current_user IS DISTINCT FROM session_user
               OR NOT v_migration_role.rolcanlogin
               OR v_migration_role.rolsuper
               OR v_migration_role.rolcreatedb
               OR v_migration_role.rolcreaterole
               OR v_migration_role.rolreplication
               OR v_migration_role.rolbypassrls THEN
                RAISE EXCEPTION
                    'Function ACL hardening must run as a dedicated non-superuser migration LOGIN without SET ROLE'
                    USING ERRCODE = '42501';
            END IF;

            SELECT rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
                   rolreplication, rolbypassrls
              INTO v_runtime_role
              FROM pg_roles
             WHERE rolname = v_runtime_role_name;

            IF NOT FOUND THEN
                RAISE EXCEPTION
                    'Configured API runtime role % does not exist',
                    v_runtime_role_name
                    USING ERRCODE = '42704';
            END IF;

            IF v_runtime_role_name = current_user
               OR NOT v_runtime_role.rolcanlogin
               OR v_runtime_role.rolsuper
               OR v_runtime_role.rolcreatedb
               OR v_runtime_role.rolcreaterole
               OR v_runtime_role.rolreplication
               OR v_runtime_role.rolbypassrls
               OR pg_has_role(v_runtime_role_name, current_user, 'MEMBER') THEN
                RAISE EXCEPTION
                    'Configured API runtime role % is not distinct and least-privileged',
                    v_runtime_role_name
                    USING ERRCODE = '42501';
            END IF;
        END;
        $fip$;
        """
    )


def _apply_function_acl_policy() -> None:
    # With no FOR ROLE clause, PostgreSQL applies this default-ACL change to
    # the current migration role. The identity guard above ensures this is the
    # dedicated non-superuser Alembic login, not a SET ROLE or superuser session.
    _, runtime_role_identifier, runtime_role_literal = _configured_runtime_role()
    _assert_dedicated_migration_identity(runtime_role_literal)
    op.execute(
        "ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
    )
    op.execute(
        """
        DO $fip$
        DECLARE
            v_function regprocedure;
        BEGIN
            FOR v_function IN
                SELECT routine.oid::regprocedure
                  FROM pg_proc AS routine
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = routine.pronamespace
                 WHERE namespace.nspname = 'public'
                   AND routine.prorettype IN (
                       'trigger'::regtype,
                       'event_trigger'::regtype
                   )
                   AND routine.proowner = (
                       SELECT oid FROM pg_roles WHERE rolname = current_user
                   )
            LOOP
                EXECUTE format(
                    'REVOKE EXECUTE ON FUNCTION %s FROM PUBLIC',
                    v_function
                );
            END LOOP;
        END;
        $fip$;
        """
    )

    for signature in _RUNTIME_TRIGGER_HELPERS:
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
        op.execute(
            f"GRANT EXECUTE ON FUNCTION {signature} TO {runtime_role_identifier}"
        )


def upgrade() -> None:
    _apply_function_acl_policy()


def downgrade() -> None:
    # Do not reintroduce PUBLIC EXECUTE during rollback. Older application
    # versions still use the same trigger helpers, so their explicit runtime
    # grants must remain in place as well.
    _apply_function_acl_policy()
