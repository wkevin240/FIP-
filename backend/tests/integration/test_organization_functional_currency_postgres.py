import os
import uuid

import asyncpg
import pytest


async def _connection() -> asyncpg.Connection:
    return await asyncpg.connect(
        host=os.getenv("POSTGRES_SERVER", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "fip_user"),
        password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )


async def _insert_organization(conn: asyncpg.Connection) -> str:
    organization_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO organizations (id, name, is_active, created_at, updated_at)
        VALUES ($1, $2, true, now(), now())
        """,
        organization_id,
        f"functional-currency-test-{organization_id}",
    )
    return organization_id


@pytest.mark.asyncio
async def test_functional_currency_constraints_and_triggers_are_deployed() -> None:
    conn = await _connection()
    try:
        column = await conn.fetchrow(
            """
            SELECT is_nullable, character_maximum_length
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'organizations'
              AND column_name = 'functional_currency_code'
            """
        )
        assert column is not None
        assert column["is_nullable"] == "YES"
        assert column["character_maximum_length"] == 3

        constraint = await conn.fetchrow(
            """
            SELECT pg_get_constraintdef(oid) AS definition
            FROM pg_constraint
            WHERE conname = 'ck_organizations_functional_currency_code'
              AND conrelid = 'organizations'::regclass
            """
        )
        assert constraint is not None
        assert "functional_currency_code" in constraint["definition"]
        assert "^[A-Z]{3}$" in constraint["definition"]

        trigger_rows = await conn.fetch(
            """
            SELECT c.relname AS table_name, t.tgname AS trigger_name,
                   pg_get_functiondef(t.tgfoid) AS function_definition
            FROM pg_trigger AS t
            JOIN pg_class AS c ON c.oid = t.tgrelid
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema()
              AND t.tgname IN (
                  'trg_organization_functional_currency_guard',
                  'trg_journal_entry_lock_organization'
              )
              AND NOT t.tgisinternal
            """
        )
        triggers = {row["trigger_name"]: row for row in trigger_rows}
        assert set(triggers) == {
            "trg_organization_functional_currency_guard",
            "trg_journal_entry_lock_organization",
        }
        assert "immutable once configured" in (
            triggers["trg_organization_functional_currency_guard"]["function_definition"].lower()
        )
        assert "before the first journal entry" in (
            triggers["trg_organization_functional_currency_guard"]["function_definition"].lower()
        )
        assert "for update" in (
            triggers["trg_journal_entry_lock_organization"]["function_definition"].lower()
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_functional_currency_is_set_once_and_cannot_be_changed_or_cleared() -> None:
    conn = await _connection()
    try:
        async with conn.transaction():
            organization_id = await _insert_organization(conn)
            await conn.execute(
                "UPDATE organizations SET functional_currency_code = 'XAF' WHERE id = $1",
                organization_id,
            )
            row = await conn.fetchrow(
                "SELECT functional_currency_code FROM organizations WHERE id = $1",
                organization_id,
            )
            assert row["functional_currency_code"] == "XAF"

            with pytest.raises(asyncpg.PostgresError, match="immutable once configured"):
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE organizations SET functional_currency_code = 'EUR' WHERE id = $1",
                        organization_id,
                    )

            with pytest.raises(asyncpg.PostgresError, match="immutable once configured"):
                async with conn.transaction():
                    await conn.execute(
                        "UPDATE organizations SET functional_currency_code = NULL WHERE id = $1",
                        organization_id,
                    )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_existing_journal_history_blocks_first_functional_currency_assignment() -> None:
    conn = await _connection()
    try:
        async with conn.transaction():
            organization_id = await _insert_organization(conn)
            fiscal_year_id = str(uuid.uuid4())
            fiscal_period_id = str(uuid.uuid4())
            journal_entry_id = str(uuid.uuid4())
            await conn.execute(
                """
                INSERT INTO fiscal_years (
                    id, name, start_date, end_date, organization_id, status, created_at, updated_at
                )
                VALUES ($1, 'FY-functional-currency-test', DATE '2026-01-01',
                        DATE '2026-12-31', $2, 'OPEN', now(), now())
                """,
                fiscal_year_id,
                organization_id,
            )
            await conn.execute(
                """
                INSERT INTO fiscal_periods (
                    id, name, start_date, end_date, status, fiscal_year_id,
                    organization_id, created_at, updated_at
                )
                VALUES ($1, 'P-functional-currency-test', DATE '2026-01-01',
                        DATE '2026-12-31', 'OPEN', $2, $3, now(), now())
                """,
                fiscal_period_id,
                fiscal_year_id,
                organization_id,
            )
            await conn.execute(
                """
                INSERT INTO journal_entries (
                    id, organization_id, fiscal_period_id, entry_date, reference,
                    description, status, idempotency_key, idempotency_hash,
                    created_by, posted_at, posted_by, reversal_of_id, created_at, updated_at
                )
                VALUES ($1, $2, $3, DATE '2026-01-02', NULL,
                        'currency configuration guard test', 'DRAFT',
                        'functional-currency-test', repeat('a', 64),
                        'functional-currency-test-actor', NULL, NULL, NULL, now(), now())
                """,
                journal_entry_id,
                organization_id,
                fiscal_period_id,
            )

            with pytest.raises(asyncpg.PostgresError, match="before the first journal entry"):
                await conn.execute(
                    "UPDATE organizations SET functional_currency_code = 'XAF' WHERE id = $1",
                    organization_id,
                )
    finally:
        await conn.close()
