"""Repair legacy fip_user grants after runtime identity became configurable.

Revision ID: 20261201_0060
Revises: 20261201_0059

This forward-only repair reconciles ACLs left by earlier versions of revisions
0049, 0050 and 0059. It grants the configured runtime identity the exact
permissions required by the close-run evidence tables and trigger helpers,
then removes those legacy grants from fip_user when it is no longer runtime.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

from app.db.migration_runtime_role import configured_runtime_role_sql


revision: str = "20261201_0060"
down_revision: Union[str, None] = "20261201_0059"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_LEGACY_RUNTIME_ROLE = "fip_user"
# Keep these signatures aligned with revision 0059. They are the only
# non-trigger helper routines that invoker-context database triggers need.
_RUNTIME_TRIGGER_HELPERS = (
    "public.fip_assert_active_organization_actor(character varying, character varying)",
    "public.fip_assert_ap_coding_subtotal(text, text)",
    "public.fip_lock_open_periods_for_dates(text, date[])",
    "public.fip_touch_fiscal_period_source_revisions(text, text[])",
    "public.fip_period_ledger_gate_passed(text, text)",
    "public.fip_assert_journal_reversal_pair_integrity(text, text)",
    "public.fip_assert_journal_ledger_postings_match(text, text)",
)


def _assert_migration_and_runtime_identities(runtime_role_literal: str) -> None:
    op.execute(
        f"""
        DO $fip$
        DECLARE
            v_migration_role record;
            v_runtime_role record;
            v_legacy_role record;
            v_runtime_role_name text := {runtime_role_literal};
        BEGIN
            SELECT oid, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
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
                    'Legacy runtime ACL repair requires a dedicated non-superuser migration LOGIN without SET ROLE'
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
               OR pg_has_role(v_runtime_role_name::name, current_user::text, 'MEMBER') THEN
                RAISE EXCEPTION
                    'Configured API runtime role % is not distinct and least-privileged',
                    v_runtime_role_name
                    USING ERRCODE = '42501';
            END IF;

            SELECT oid, rolsuper, rolcreatedb, rolcreaterole,
                   rolreplication, rolbypassrls
              INTO v_legacy_role
              FROM pg_roles
             WHERE rolname = 'fip_user';

            IF FOUND AND v_runtime_role_name <> 'fip_user' THEN
                IF v_legacy_role.rolsuper
                   OR v_legacy_role.rolcreatedb
                   OR v_legacy_role.rolcreaterole
                   OR v_legacy_role.rolreplication
                   OR v_legacy_role.rolbypassrls THEN
                    RAISE EXCEPTION
                        'Legacy role fip_user has elevated attributes; remediate it with a DBA before ACL repair'
                        USING ERRCODE = '42501';
                END IF;

                IF pg_has_role(
                       v_runtime_role_name::name,
                       'fip_user'::name,
                       'MEMBER'
                   ) THEN
                    RAISE EXCEPTION
                        'Configured API runtime role is a member of legacy fip_user and can assume its privileges; remove that membership before ACL repair'
                        USING ERRCODE = '42501';
                END IF;

                IF current_user = 'fip_user'
                   OR pg_has_role('fip_user', current_user::text, 'USAGE')
                   OR pg_has_role('fip_user', current_user::text, 'MEMBER')
                   OR pg_has_role('fip_user', v_runtime_role_name::name, 'USAGE')
                   OR pg_has_role('fip_user', v_runtime_role_name::name, 'MEMBER') THEN
                    RAISE EXCEPTION
                        'Legacy role fip_user is the migration identity or inherits migration/runtime privileges; remediate role membership before ACL repair'
                        USING ERRCODE = '42501';
                END IF;

                IF EXISTS (
                    SELECT 1
                      FROM pg_class AS relation
                      JOIN pg_namespace AS namespace
                        ON namespace.oid = relation.relnamespace
                     WHERE namespace.nspname = 'public'
                       AND relation.relname IN (
                           'fiscal_period_close_runs',
                           'fiscal_period_close_run_events'
                       )
                       AND relation.relowner = v_legacy_role.oid
                ) OR EXISTS (
                    SELECT 1
                      FROM pg_proc AS routine
                      JOIN pg_namespace AS namespace
                        ON namespace.oid = routine.pronamespace
                     WHERE namespace.nspname = 'public'
                       AND routine.oid IN (
                           'public.fip_assert_active_organization_actor(character varying, character varying)'::regprocedure,
                           'public.fip_assert_ap_coding_subtotal(text, text)'::regprocedure,
                           'public.fip_lock_open_periods_for_dates(text, date[])'::regprocedure,
                           'public.fip_touch_fiscal_period_source_revisions(text, text[])'::regprocedure,
                           'public.fip_period_ledger_gate_passed(text, text)'::regprocedure,
                           'public.fip_assert_journal_reversal_pair_integrity(text, text)'::regprocedure,
                           'public.fip_assert_journal_ledger_postings_match(text, text)'::regprocedure
                       )
                       AND routine.proowner = v_legacy_role.oid
                ) THEN
                    RAISE EXCEPTION
                        'Legacy role fip_user owns ACL repair targets; transfer object ownership to the migration owner with a reviewed DBA procedure before upgrading'
                        USING ERRCODE = '42501';
                END IF;
            END IF;
        END;
        $fip$;
        """
    )


def _assert_legacy_role_has_no_effective_access() -> None:
    op.execute(
        """
        DO $fip$
        DECLARE
            v_function regprocedure;
        BEGIN
            IF has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'SELECT'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'INSERT'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'SELECT'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'INSERT'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'UPDATE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'DELETE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'TRUNCATE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'UPDATE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'DELETE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'TRUNCATE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'REFERENCES'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'TRIGGER'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'REFERENCES'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'TRIGGER'
               )
               OR has_any_column_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'SELECT'
               )
               OR has_any_column_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'INSERT'
               )
               OR has_any_column_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'UPDATE'
               )
               OR has_any_column_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'REFERENCES'
               )
               OR has_any_column_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'SELECT'
               )
               OR has_any_column_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'INSERT'
               )
               OR has_any_column_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'UPDATE'
               )
               OR has_any_column_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'REFERENCES'
               ) THEN
                RAISE EXCEPTION
                    'Legacy role fip_user retains effective privileges on fiscal-period close evidence tables'
                    USING ERRCODE = '42501';
            END IF;

            FOREACH v_function IN ARRAY ARRAY[
                'public.fip_assert_active_organization_actor(character varying, character varying)'::regprocedure,
                'public.fip_assert_ap_coding_subtotal(text, text)'::regprocedure,
                'public.fip_lock_open_periods_for_dates(text, date[])'::regprocedure,
                'public.fip_touch_fiscal_period_source_revisions(text, text[])'::regprocedure,
                'public.fip_period_ledger_gate_passed(text, text)'::regprocedure,
                'public.fip_assert_journal_reversal_pair_integrity(text, text)'::regprocedure,
                'public.fip_assert_journal_ledger_postings_match(text, text)'::regprocedure
            ]
            LOOP
                IF has_function_privilege('fip_user', v_function, 'EXECUTE') THEN
                    RAISE EXCEPTION
                        'Legacy role fip_user retains effective EXECUTE on %',
                        v_function
                        USING ERRCODE = '42501';
                END IF;
            END LOOP;
        END;
        $fip$;
        """
    )


def _repair_runtime_acls() -> None:
    runtime_role, runtime_role_identifier, runtime_role_literal = (
        configured_runtime_role_sql()
    )
    _assert_migration_and_runtime_identities(runtime_role_literal)

    # Re-establish the exact table contract rather than only revoking the
    # three historically prohibited mutation privileges.
    op.execute(
        "REVOKE ALL PRIVILEGES ON TABLE "
        "public.fiscal_period_close_runs, "
        "public.fiscal_period_close_run_events "
        f"FROM {runtime_role_identifier}"
    )
    op.execute(
        "GRANT SELECT, INSERT ON TABLE "
        "public.fiscal_period_close_runs, "
        "public.fiscal_period_close_run_events "
        f"TO {runtime_role_identifier}"
    )

    for signature in _RUNTIME_TRIGGER_HELPERS:
        op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC")
        op.execute(
            f"GRANT EXECUTE ON FUNCTION {signature} TO {runtime_role_identifier}"
        )

    legacy_role_exists = op.get_bind().execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = :role)"),
        {"role": _LEGACY_RUNTIME_ROLE},
    ).scalar_one()

    if legacy_role_exists and runtime_role != _LEGACY_RUNTIME_ROLE:
        op.execute(
            "REVOKE ALL PRIVILEGES ON TABLE "
            "public.fiscal_period_close_runs, "
            "public.fiscal_period_close_run_events "
            "FROM fip_user"
        )
        for signature in _RUNTIME_TRIGGER_HELPERS:
            op.execute(f"REVOKE EXECUTE ON FUNCTION {signature} FROM fip_user")
        _assert_legacy_role_has_no_effective_access()


def upgrade() -> None:
    _repair_runtime_acls()


def downgrade() -> None:
    # This security repair is intentionally monotonic. Rolling back the
    # application must not restore stale grants to the former runtime role.
    _repair_runtime_acls()
