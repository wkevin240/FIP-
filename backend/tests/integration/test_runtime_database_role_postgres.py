"""PostgreSQL contract for the least-privilege FIP runtime identity."""

import os
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db.runtime_role_guard import (
    RuntimeDatabaseRoleError,
    assert_runtime_database_role,
)


@asynccontextmanager
async def database_session(*, migration: bool = False):
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        yield None
        return

    if migration:
        username = os.getenv("POSTGRES_MIGRATION_USER")
        password = os.getenv("POSTGRES_MIGRATION_PASSWORD")
        if not username or not password:
            yield None
            return
    else:
        username = os.getenv("POSTGRES_USER", "fip_user")
        password = os.getenv("POSTGRES_PASSWORD", "fip_password")

    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            database=os.getenv("POSTGRES_DB", "fip_db"),
        ),
        pool_pre_ping=True,
    )
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                async with AsyncSession(
                    bind=connection,
                    expire_on_commit=False,
                    autoflush=False,
                    join_transaction_mode="create_savepoint",
                ) as session:
                    yield session
                    await session.rollback()
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_role_is_not_owner_of_application_objects_and_cannot_rewrite_close_run_evidence():
    async with database_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        runtime_role = os.getenv("POSTGRES_USER", "fip_user")
        await assert_runtime_database_role(session, expected_role=runtime_role)

        privileges = (
            await session.execute(
                text(
                    """
                    SELECT relation.relname AS table_name,
                           has_table_privilege(current_user, relation.oid, 'SELECT') AS can_select,
                           has_table_privilege(current_user, relation.oid, 'INSERT') AS can_insert,
                           has_table_privilege(current_user, relation.oid, 'UPDATE') AS can_update,
                           has_any_column_privilege(current_user, relation.oid, 'UPDATE')
                               AS can_update_any_column,
                           has_table_privilege(current_user, relation.oid, 'DELETE') AS can_delete,
                           has_table_privilege(current_user, relation.oid, 'TRUNCATE') AS can_truncate,
                           has_table_privilege(current_user, relation.oid, 'TRIGGER') AS can_create_trigger
                      FROM pg_class AS relation
                      JOIN pg_namespace AS namespace
                        ON namespace.oid = relation.relnamespace
                     WHERE namespace.nspname = 'public'
                       AND relation.relname IN (
                           'fiscal_period_close_runs',
                           'fiscal_period_close_run_events'
                       )
                    """
                )
            )
        ).mappings().all()

        assert {row["table_name"] for row in privileges} == {
            "fiscal_period_close_runs",
            "fiscal_period_close_run_events",
        }
        for row in privileges:
            assert row["can_select"] is True
            assert row["can_insert"] is True
            assert row["can_update"] is False
            assert row["can_update_any_column"] is False
            assert row["can_delete"] is False
            assert row["can_truncate"] is False
            assert row["can_create_trigger"] is False

        for statement in (
            "UPDATE fiscal_period_close_runs SET snapshot_json = '{}' WHERE FALSE",
            "DELETE FROM fiscal_period_close_runs WHERE FALSE",
            "TRUNCATE fiscal_period_close_run_events",
            "CREATE TABLE public.fip_runtime_role_probe (id integer)",
            "ALTER TABLE journal_entries ADD COLUMN fip_runtime_role_probe integer",
            "SELECT id FROM fiscal_period_close_runs FOR UPDATE",
            "SELECT id FROM fiscal_period_close_run_events FOR UPDATE",
        ):
            with pytest.raises(DBAPIError) as denied:
                async with session.begin_nested():
                    await session.execute(text(statement))
            assert getattr(denied.value.orig, "sqlstate", None) == "42501"

        migration_role = os.getenv("POSTGRES_MIGRATION_USER", "fip_migrator")
        with pytest.raises(DBAPIError) as role_switch:
            async with session.begin_nested():
                await session.execute(text(f'SET ROLE "{migration_role}"'))
        assert getattr(role_switch.value.orig, "sqlstate", None) == "42501"


@pytest.mark.asyncio
async def test_migration_owner_is_rejected_as_the_runtime_identity():
    async with database_session(migration=True) as session:
        if session is None:
            pytest.skip("Separate migration database credentials are not configured")

        migration_role = os.getenv("POSTGRES_MIGRATION_USER", "fip_migrator")
        with pytest.raises(RuntimeDatabaseRoleError, match="Unsafe PostgreSQL runtime role"):
            await assert_runtime_database_role(session, expected_role=migration_role)


@pytest.mark.asyncio
async def test_runtime_role_has_execute_only_on_required_trigger_helpers() -> None:
    async with database_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        rows = (
            await session.execute(
                text(
                    """
                    SELECT routine.proname,
                           routine.oid::regprocedure::text AS signature,
                           routine.proacl IS NOT NULL AS has_explicit_acl,
                           has_function_privilege(
                               current_user, routine.oid, 'EXECUTE'
                           ) AS runtime_can_execute,
                           EXISTS (
                               SELECT 1
                                 FROM aclexplode(routine.proacl) AS acl
                                WHERE acl.grantee = 0
                                  AND acl.privilege_type = 'EXECUTE'
                           ) AS public_can_execute
                      FROM pg_proc AS routine
                      JOIN pg_namespace AS namespace
                        ON namespace.oid = routine.pronamespace
                     WHERE namespace.nspname = 'public'
                       AND routine.proname IN (
                           'fip_assert_active_organization_actor',
                           'fip_assert_ap_coding_subtotal',
                           'fip_lock_open_periods_for_dates',
                           'fip_touch_fiscal_period_source_revisions',
                           'fip_period_ledger_gate_passed',
                           'fip_assert_journal_reversal_pair_integrity',
                           'fip_assert_journal_ledger_postings_match'
                       )
                    """
                )
            )
        ).mappings().all()

        expected = {
            "fip_assert_active_organization_actor",
            "fip_assert_ap_coding_subtotal",
            "fip_lock_open_periods_for_dates",
            "fip_touch_fiscal_period_source_revisions",
            "fip_period_ledger_gate_passed",
            "fip_assert_journal_reversal_pair_integrity",
            "fip_assert_journal_ledger_postings_match",
        }
        assert {row["proname"] for row in rows} == expected
        for row in rows:
            assert row["has_explicit_acl"] is True, row["signature"]
            assert row["runtime_can_execute"] is True, row["signature"]
            assert row["public_can_execute"] is False, row["signature"]


@pytest.mark.asyncio
async def test_migration_role_does_not_grant_public_execute_to_new_functions() -> None:
    async with database_session(migration=True) as session:
        if session is None:
            pytest.skip("Separate migration database credentials are not configured")

        identity = (
            await session.execute(
                text(
                    """
                    SELECT current_user,
                           session_user,
                           rolcanlogin,
                           rolsuper,
                           rolcreatedb,
                           rolcreaterole,
                           rolreplication,
                           rolbypassrls
                      FROM pg_roles
                     WHERE rolname = current_user
                    """
                )
            )
        ).mappings().one()
        assert identity["current_user"] == identity["session_user"]
        assert identity["current_user"] == os.getenv(
            "POSTGRES_MIGRATION_USER", "fip_migrator"
        )
        assert identity["rolcanlogin"] is True
        assert identity["rolsuper"] is False
        assert identity["rolcreatedb"] is False
        assert identity["rolcreaterole"] is False
        assert identity["rolreplication"] is False
        assert identity["rolbypassrls"] is False

        runtime_role = os.getenv("POSTGRES_USER", "fip_user")
        probe_name = "fip_default_execute_probe_20261201"
        await session.execute(
            text(
                f"""
                CREATE FUNCTION public.{probe_name}()
                RETURNS integer
                LANGUAGE sql
                AS $$ SELECT 1 $$;
                """
            )
        )
        row = (
            await session.execute(
                text(
                    """
                    SELECT has_function_privilege(
                               :runtime_role, routine.oid, 'EXECUTE'
                           ) AS runtime_can_execute,
                           routine.proacl IS NOT NULL AS has_explicit_acl
                      FROM pg_proc AS routine
                      JOIN pg_namespace AS namespace
                        ON namespace.oid = routine.pronamespace
                     WHERE namespace.nspname = 'public'
                       AND routine.proname = :probe_name
                       AND routine.pronargs = 0
                    """
                ),
                {"runtime_role": runtime_role, "probe_name": probe_name},
            )
        ).mappings().one()

        assert row["has_explicit_acl"] is True
        assert row["runtime_can_execute"] is False



@pytest.mark.asyncio
async def test_runtime_role_cannot_call_migration_owned_trigger_entry_points() -> None:
    async with database_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        migration_role = os.getenv("POSTGRES_MIGRATION_USER", "fip_migrator")
        rows = (
            await session.execute(
                text(
                    """
                    SELECT routine.oid::regprocedure::text AS signature
                      FROM pg_proc AS routine
                      JOIN pg_namespace AS namespace
                        ON namespace.oid = routine.pronamespace
                      JOIN pg_roles AS owner_role
                        ON owner_role.oid = routine.proowner
                     WHERE namespace.nspname = 'public'
                       AND routine.prorettype IN ('trigger'::regtype, 'event_trigger'::regtype)
                       AND owner_role.rolname = :migration_role
                       AND has_function_privilege(
                           current_user, routine.oid, 'EXECUTE'
                       )
                    """
                ),
                {"migration_role": migration_role},
            )
        ).mappings().all()

        assert rows == []



@pytest.mark.asyncio
async def test_legacy_fip_user_has_no_effective_runtime_acl_after_repair() -> None:
    async with database_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        runtime_role = os.getenv("POSTGRES_USER", "fip_user")
        if runtime_role == "fip_user":
            pytest.skip("fip_user is still the configured runtime identity")

        legacy_role_exists = (
            await session.execute(
                text("SELECT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fip_user')")
            )
        ).scalar_one()
        if not legacy_role_exists:
            pytest.skip("Legacy fip_user role is not present in this database")

        table_rows = (
            await session.execute(
                text(
                    """
                    SELECT relation.relname,
                           has_table_privilege(current_user, relation.oid, 'SELECT')
                               AS runtime_select,
                           has_table_privilege(current_user, relation.oid, 'INSERT')
                               AS runtime_insert,
                           has_table_privilege(current_user, relation.oid, 'UPDATE')
                               AS runtime_update,
                           has_table_privilege(current_user, relation.oid, 'DELETE')
                               AS runtime_delete,
                           has_table_privilege(current_user, relation.oid, 'TRUNCATE')
                               AS runtime_truncate,
                           has_table_privilege(current_user, relation.oid, 'TRIGGER')
                               AS runtime_trigger,
                           has_table_privilege(current_user, relation.oid, 'REFERENCES')
                               AS runtime_references,
                           has_table_privilege('fip_user', relation.oid, 'SELECT')
                               AS legacy_select,
                           has_table_privilege('fip_user', relation.oid, 'INSERT')
                               AS legacy_insert,
                           has_table_privilege('fip_user', relation.oid, 'UPDATE')
                               AS legacy_update,
                           has_table_privilege('fip_user', relation.oid, 'DELETE')
                               AS legacy_delete,
                           has_table_privilege('fip_user', relation.oid, 'TRUNCATE')
                               AS legacy_truncate,
                           has_table_privilege('fip_user', relation.oid, 'TRIGGER')
                               AS legacy_trigger,
                           has_table_privilege('fip_user', relation.oid, 'REFERENCES')
                               AS legacy_references,
                           has_any_column_privilege('fip_user', relation.oid, 'SELECT')
                               AS legacy_column_select,
                           has_any_column_privilege('fip_user', relation.oid, 'INSERT')
                               AS legacy_column_insert,
                           has_any_column_privilege('fip_user', relation.oid, 'UPDATE')
                               AS legacy_column_update,
                           has_any_column_privilege('fip_user', relation.oid, 'REFERENCES')
                               AS legacy_column_references
                      FROM pg_class AS relation
                      JOIN pg_namespace AS namespace
                        ON namespace.oid = relation.relnamespace
                     WHERE namespace.nspname = 'public'
                       AND relation.relname IN (
                           'fiscal_period_close_runs',
                           'fiscal_period_close_run_events'
                       )
                     ORDER BY relation.relname
                    """
                )
            )
        ).mappings().all()

        assert {row["relname"] for row in table_rows} == {
            "fiscal_period_close_runs",
            "fiscal_period_close_run_events",
        }
        for row in table_rows:
            assert row["runtime_select"] is True, row["relname"]
            assert row["runtime_insert"] is True, row["relname"]
            for privilege in (
                "runtime_update",
                "runtime_delete",
                "runtime_truncate",
                "runtime_trigger",
                "runtime_references",
                "legacy_select",
                "legacy_insert",
                "legacy_update",
                "legacy_delete",
                "legacy_truncate",
                "legacy_trigger",
                "legacy_references",
                "legacy_column_select",
                "legacy_column_insert",
                "legacy_column_update",
                "legacy_column_references",
            ):
                assert row[privilege] is False, (row["relname"], privilege)

        helper_rows = (
            await session.execute(
                text(
                    """
                    SELECT routine.proname,
                           has_function_privilege(
                               current_user, routine.oid, 'EXECUTE'
                           ) AS runtime_execute,
                           has_function_privilege(
                               'fip_user', routine.oid, 'EXECUTE'
                           ) AS legacy_execute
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
                    """
                )
            )
        ).mappings().all()

        assert len(helper_rows) == 7
        for row in helper_rows:
            assert row["runtime_execute"] is True, row["proname"]
            assert row["legacy_execute"] is False, row["proname"]
