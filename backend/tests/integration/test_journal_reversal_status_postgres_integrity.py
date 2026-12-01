import os

import asyncpg
import pytest


class _RollbackFixture(Exception):
    pass


@pytest.mark.asyncio
async def test_reversed_status_requires_posted_reversal() -> None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    connection = await asyncpg.connect(
        host=server,
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "fip_user"),
        password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )
    try:
        definition = await connection.fetchval(
            """
            SELECT pg_get_triggerdef(oid)
            FROM pg_trigger
            WHERE tgrelid = 'journal_entries'::regclass
              AND tgname = 'trg_journal_reversal_status_integrity'
            """
        )
        assert definition is not None
        assert "DEFERRABLE INITIALLY DEFERRED" in definition

        try:
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO organizations (id, name, is_active, created_at, updated_at)
                    VALUES ('reversal-status-org', 'integration-only', TRUE, NOW(), NOW())
                    """
                )
                await connection.execute(
                    """
                    INSERT INTO fiscal_years (id, name, start_date, end_date, organization_id, status, created_at, updated_at)
                    VALUES ('reversal-status-year', '2026', '2026-01-01', '2026-12-31', 'reversal-status-org', 'OPEN', NOW(), NOW())
                    """
                )
                await connection.execute(
                    """
                    INSERT INTO fiscal_periods (id, name, start_date, end_date, status, fiscal_year_id, organization_id, created_at, updated_at)
                    VALUES ('reversal-status-period', 'January 2026', '2026-01-01', '2026-01-31', 'OPEN', 'reversal-status-year', 'reversal-status-org', NOW(), NOW())
                    """
                )
                await connection.execute(
                    """
                    INSERT INTO accounts (id, organization_id, code, name, is_active, account_type, level, path, created_at, updated_at)
                    VALUES ('reversal-status-account', 'reversal-status-org', 'TEST-STATUS', 'Integration account', TRUE, 'TEST', 1, '/', NOW(), NOW())
                    """
                )
                await connection.execute(
                    """
                    INSERT INTO journal_entries
                        (id, organization_id, fiscal_period_id, entry_date, description, status, idempotency_key, idempotency_hash, created_by, created_at, updated_at)
                    VALUES
                        ('reversal-status-original', 'reversal-status-org', 'reversal-status-period', '2026-01-10', 'integration-only', 'DRAFT', 'reversal-status-original-key', repeat('a', 64), 'journal-reversal-status-test-creator', NOW(), NOW())
                    """
                )
                await connection.execute(
                    """
                    INSERT INTO journal_entry_lines
                        (id, journal_entry_id, line_number, account_id, debit, credit, created_at, updated_at)
                    VALUES
                        ('reversal-status-original-debit', 'reversal-status-original', 1, 'reversal-status-account', 100.00, 0.00, NOW(), NOW()),
                        ('reversal-status-original-credit', 'reversal-status-original', 2, 'reversal-status-account', 0.00, 100.00, NOW(), NOW())
                    """
                )

                await connection.execute(
                    """
                    UPDATE journal_entries
                    SET status = 'POSTED',
                        posted_at = TIMESTAMPTZ '2026-01-10 12:00:00+00',
                        posted_by = 'journal-reversal-status-test-actor'
                    WHERE id = 'reversal-status-original'
                    """
                )

                with pytest.raises(asyncpg.PostgresError) as error:
                    async with connection.transaction():
                        await connection.execute(
                            "UPDATE journal_entries SET status = 'REVERSED' WHERE id = 'reversal-status-original'"
                        )
                        await connection.execute("SET CONSTRAINTS trg_journal_reversal_status_integrity IMMEDIATE")
                assert error.value.sqlstate == "23514"

                await connection.execute(
                    """
                    INSERT INTO users
                        (id, email, hashed_password, is_active, is_superuser, created_at, updated_at)
                    VALUES
                        ('reversal-status-requester', 'reversal-status-requester@example.invalid', 'integration-only', TRUE, FALSE, NOW(), NOW()),
                        ('reversal-status-manager', 'reversal-status-manager@example.invalid', 'integration-only', TRUE, FALSE, NOW(), NOW())
                    """
                )
                await connection.execute(
                    """
                    INSERT INTO organization_memberships
                        (id, user_id, organization_id, role, is_active, created_at, updated_at)
                    VALUES
                        ('reversal-status-membership-requester', 'reversal-status-requester', 'reversal-status-org', 'ACCOUNTANT', TRUE, NOW(), NOW()),
                        ('reversal-status-membership-manager', 'reversal-status-manager', 'reversal-status-org', 'MANAGER', TRUE, NOW(), NOW())
                    """
                )
                request_id = "00000000-0000-4000-8000-000000000049"
                await connection.execute(
                    """
                    INSERT INTO journal_entry_reversal_events
                        (id, created_at, updated_at, organization_id, journal_entry_id,
                         sequence_number, request_id, event_type, reason, actor_id)
                    VALUES
                        ('reversal-status-event-requested', NOW(), NOW(), 'reversal-status-org',
                         'reversal-status-original', 1, $1, 'REVERSAL_REQUESTED',
                         'Integration-only reversal request', 'reversal-status-requester')
                    """,
                    request_id,
                )
                await connection.execute(
                    """
                    INSERT INTO journal_entry_reversal_events
                        (id, created_at, updated_at, organization_id, journal_entry_id,
                         sequence_number, request_id, event_type, reason, actor_id)
                    VALUES
                        ('reversal-status-event-approved', NOW(), NOW(), 'reversal-status-org',
                         'reversal-status-original', 2, $1, 'REVERSAL_APPROVED',
                         'Integration-only independent approval', 'reversal-status-manager')
                    """,
                    request_id,
                )

                with pytest.raises(asyncpg.PostgresError) as update_error:
                    async with connection.transaction():
                        await connection.execute(
                            """
                            UPDATE journal_entry_reversal_events
                            SET reason = 'tampered'
                            WHERE id = 'reversal-status-event-requested'
                            """
                        )
                assert update_error.value.sqlstate == "55000"

                with pytest.raises(asyncpg.PostgresError) as delete_error:
                    async with connection.transaction():
                        await connection.execute(
                            """
                            DELETE FROM journal_entry_reversal_events
                            WHERE id = 'reversal-status-event-requested'
                            """
                        )
                assert delete_error.value.sqlstate == "55000"

                with pytest.raises(asyncpg.PostgresError) as truncate_error:
                    async with connection.transaction():
                        await connection.execute("TRUNCATE journal_entry_reversal_events")
                assert truncate_error.value.sqlstate == "55000"

                await connection.execute(
                    """
                    INSERT INTO journal_entries
                        (id, organization_id, fiscal_period_id, entry_date, description, status,
                         idempotency_key, idempotency_hash, reversal_of_id, created_by,
                         created_at, updated_at)
                    VALUES
                        ('reversal-status-reversal', 'reversal-status-org', 'reversal-status-period',
                         '2026-01-10', 'integration-only', 'DRAFT',
                         'reversal-status-reversal-key', repeat('b', 64),
                         'reversal-status-original', 'reversal-status-manager', NOW(), NOW())
                    """
                )
                await connection.execute(
                    """
                    INSERT INTO journal_entry_lines
                        (id, journal_entry_id, line_number, account_id, debit, credit, created_at, updated_at)
                    VALUES
                        ('reversal-status-reversal-debit', 'reversal-status-reversal', 1, 'reversal-status-account', 0.00, 100.00, NOW(), NOW()),
                        ('reversal-status-reversal-credit', 'reversal-status-reversal', 2, 'reversal-status-account', 100.00, 0.00, NOW(), NOW())
                    """
                )
                await connection.execute(
                    """
                    UPDATE journal_entries
                    SET status = 'POSTED',
                        posted_at = TIMESTAMPTZ '2026-01-10 12:05:00+00',
                        posted_by = 'reversal-status-manager'
                    WHERE id = 'reversal-status-reversal'
                    """
                )
                await connection.execute(
                    "UPDATE journal_entries SET status = 'REVERSED' WHERE id = 'reversal-status-original'"
                )
                status = await connection.fetchval(
                    "SELECT status::text FROM journal_entries WHERE id = 'reversal-status-original'"
                )
                assert status == "REVERSED"

                with pytest.raises(asyncpg.PostgresError) as error:
                    async with connection.transaction():
                        await connection.execute(
                            "UPDATE journal_entries SET status = 'DRAFT' WHERE id = 'reversal-status-reversal'"
                        )
                        await connection.execute("SET CONSTRAINTS trg_journal_reversal_status_integrity IMMEDIATE")
                assert error.value.sqlstate == "23514"

                raise _RollbackFixture
        except _RollbackFixture:
            pass
    finally:
        await connection.close()
