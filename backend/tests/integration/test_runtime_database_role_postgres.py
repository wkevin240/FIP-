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
