import os
from uuid import uuid4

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
                await connection.execute(
                    """
                    INSERT INTO ledger_postings
                        (id, organization_id, fiscal_period_id, journal_entry_id,
                         journal_entry_line_id, account_id, posting_date, line_number,
                         description, debit, credit)
                    VALUES
                        ('reversal-status-source-posting-debit', 'reversal-status-org',
                         'reversal-status-period', 'reversal-status-original',
                         'reversal-status-original-debit', 'reversal-status-account',
                         '2026-01-10', 1, 'integration-only', 100.00, 0.00),
                        ('reversal-status-source-posting-credit', 'reversal-status-org',
                         'reversal-status-period', 'reversal-status-original',
                         'reversal-status-original-credit', 'reversal-status-account',
                         '2026-01-10', 2, 'integration-only', 0.00, 100.00)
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
                # Flush the no-op deferred approval trigger for REQUESTED before
                # attempting TRUNCATE; PostgreSQL rejects TRUNCATE while deferred
                # row-trigger events remain pending.
                await connection.execute(
                    "SET CONSTRAINTS trg_journal_reversal_approval_pair_integrity IMMEDIATE"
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
                # The runtime role may be denied by ACL before the append-only trigger runs.
                assert update_error.value.sqlstate in {"42501", "55000"}

                with pytest.raises(asyncpg.PostgresError) as delete_error:
                    async with connection.transaction():
                        await connection.execute(
                            """
                            DELETE FROM journal_entry_reversal_events
                            WHERE id = 'reversal-status-event-requested'
                            """
                        )
                assert delete_error.value.sqlstate in {"42501", "55000"}

                with pytest.raises(asyncpg.PostgresError) as truncate_error:
                    async with connection.transaction():
                        await connection.execute("TRUNCATE journal_entry_reversal_events")
                assert truncate_error.value.sqlstate in {"42501", "55000"}

                await connection.execute(
                    "SET CONSTRAINTS trg_journal_reversal_approval_pair_integrity DEFERRED"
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
                    """
                    INSERT INTO ledger_postings
                        (id, organization_id, fiscal_period_id, journal_entry_id,
                         journal_entry_line_id, account_id, posting_date, line_number,
                         description, debit, credit)
                    VALUES
                        ('reversal-status-reversal-posting-debit', 'reversal-status-org',
                         'reversal-status-period', 'reversal-status-reversal',
                         'reversal-status-reversal-debit', 'reversal-status-account',
                         '2026-01-10', 1, 'integration-only', 0.00, 100.00),
                        ('reversal-status-reversal-posting-credit', 'reversal-status-org',
                         'reversal-status-period', 'reversal-status-reversal',
                         'reversal-status-reversal-credit', 'reversal-status-account',
                         '2026-01-10', 2, 'integration-only', 100.00, 0.00)
                    """
                )
                await connection.execute(
                    "UPDATE journal_entries SET status = 'REVERSED' WHERE id = 'reversal-status-original'"
                )
                status = await connection.fetchval(
                    "SELECT status::text FROM journal_entries WHERE id = 'reversal-status-original'"
                )
                assert status == "REVERSED"
                await connection.execute(
                    "SET CONSTRAINTS trg_journal_reversal_status_integrity, "
                    "trg_journal_reversal_approval_pair_integrity IMMEDIATE"
                )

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



@pytest.mark.asyncio
async def test_approved_reversal_requires_exact_posted_inverse_lines_postgres() -> None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    suffix = uuid4().hex[:12]
    organization_id = f"reversal-pair-org-{suffix}"
    fiscal_year_id = f"reversal-pair-year-{suffix}"
    fiscal_period_id = f"reversal-pair-period-{suffix}"
    creator_id = f"reversal-pair-creator-{suffix}"
    requester_id = f"reversal-pair-requester-{suffix}"
    manager_id = f"reversal-pair-manager-{suffix}"
    debit_account_id = f"reversal-pair-debit-{suffix}"
    credit_account_id = f"reversal-pair-credit-{suffix}"
    original_id = f"reversal-pair-original-{suffix}"
    reversal_id = f"reversal-pair-reversal-{suffix}"

    connection = await asyncpg.connect(
        host=server,
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "fip_user"),
        password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )
    try:
        try:
            async with connection.transaction():
                await connection.execute(
                    """
                    INSERT INTO organizations (id, name, is_active, created_at, updated_at)
                    VALUES ($1, 'integration-only reversal pair', TRUE, NOW(), NOW())
                    """,
                    organization_id,
                )
                await connection.execute(
                    """
                    INSERT INTO fiscal_years
                        (id, name, start_date, end_date, organization_id, status, created_at, updated_at)
                    VALUES ($1, '2026', '2026-01-01', '2026-12-31', $2, 'OPEN', NOW(), NOW())
                    """,
                    fiscal_year_id,
                    organization_id,
                )
                await connection.execute(
                    """
                    INSERT INTO fiscal_periods
                        (id, name, start_date, end_date, status, fiscal_year_id,
                         organization_id, created_at, updated_at)
                    VALUES ($1, 'January 2026', '2026-01-01', '2026-01-31',
                            'OPEN', $2, $3, NOW(), NOW())
                    """,
                    fiscal_period_id,
                    fiscal_year_id,
                    organization_id,
                )
                await connection.execute(
                    """
                    INSERT INTO users
                        (id, email, hashed_password, is_active, is_superuser, created_at, updated_at)
                    VALUES
                        ($1, $2, 'integration-only', TRUE, FALSE, NOW(), NOW()),
                        ($3, $4, 'integration-only', TRUE, FALSE, NOW(), NOW()),
                        ($5, $6, 'integration-only', TRUE, FALSE, NOW(), NOW())
                    """,
                    creator_id,
                    f"{creator_id}@example.invalid",
                    requester_id,
                    f"{requester_id}@example.invalid",
                    manager_id,
                    f"{manager_id}@example.invalid",
                )
                await connection.execute(
                    """
                    INSERT INTO organization_memberships
                        (id, user_id, organization_id, role, is_active, created_at, updated_at)
                    VALUES
                        ($1, $2, $3, 'ACCOUNTANT', TRUE, NOW(), NOW()),
                        ($4, $5, $3, 'ACCOUNTANT', TRUE, NOW(), NOW()),
                        ($6, $7, $3, 'MANAGER', TRUE, NOW(), NOW())
                    """,
                    f"reversal-pair-membership-creator-{suffix}",
                    creator_id,
                    organization_id,
                    f"reversal-pair-membership-requester-{suffix}",
                    requester_id,
                    f"reversal-pair-membership-manager-{suffix}",
                    manager_id,
                )
                await connection.execute(
                    """
                    INSERT INTO accounts
                        (id, organization_id, code, name, is_active, account_type,
                         level, path, created_at, updated_at)
                    VALUES
                        ($1, $2, $3, 'Debit fixture', TRUE, 'TEST', 1, '/', NOW(), NOW()),
                        ($4, $2, $5, 'Credit fixture', TRUE, 'TEST', 1, '/', NOW(), NOW())
                    """,
                    debit_account_id,
                    organization_id,
                    f"RPD{suffix.upper()}",
                    credit_account_id,
                    f"RPC{suffix.upper()}",
                )
                await connection.execute(
                    """
                    INSERT INTO journal_entries
                        (id, organization_id, fiscal_period_id, entry_date, description, status,
                         idempotency_key, idempotency_hash, created_by, created_at, updated_at)
                    VALUES ($1, $2, $3, '2026-01-10', 'Original journal', 'DRAFT',
                            $4, repeat('a', 64), $5, NOW(), NOW())
                    """,
                    original_id,
                    organization_id,
                    fiscal_period_id,
                    f"original-key-{suffix}",
                    creator_id,
                )
                await connection.execute(
                    """
                    INSERT INTO journal_entry_lines
                        (id, journal_entry_id, line_number, account_id, debit, credit, created_at, updated_at)
                    VALUES
                        ($1, $2, 1, $3, 100.00, 0.00, NOW(), NOW()),
                        ($4, $2, 2, $5, 0.00, 100.00, NOW(), NOW())
                    """,
                    f"reversal-pair-source-debit-{suffix}",
                    original_id,
                    debit_account_id,
                    f"reversal-pair-source-credit-{suffix}",
                    credit_account_id,
                )
                await connection.execute(
                    """
                    UPDATE journal_entries
                       SET status = 'POSTED',
                           posted_at = TIMESTAMPTZ '2026-01-10 12:00:00+00',
                           posted_by = $2
                     WHERE id = $1
                    """,
                    original_id,
                    requester_id,
                )
                await connection.execute(
                    """
                    INSERT INTO ledger_postings
                        (id, organization_id, fiscal_period_id, journal_entry_id,
                         journal_entry_line_id, account_id, posting_date, line_number,
                         description, debit, credit)
                    VALUES
                        ($1, $2, $3, $4, $5, $6, '2026-01-10', 1, 'integration-only', 100.00, 0.00),
                        ($7, $2, $3, $4, $8, $9, '2026-01-10', 2, 'integration-only', 0.00, 100.00)
                    """,
                    f"reversal-pair-source-posting-debit-{suffix}",
                    organization_id,
                    fiscal_period_id,
                    original_id,
                    f"reversal-pair-source-debit-{suffix}",
                    debit_account_id,
                    f"reversal-pair-source-posting-credit-{suffix}",
                    f"reversal-pair-source-credit-{suffix}",
                    credit_account_id,
                )

                # Case 1: a balanced reversal with the wrong amount must not
                # satisfy the approved reversal lifecycle.
                request_id = str(uuid4())
                try:
                    async with connection.transaction():
                        await connection.execute(
                            """
                            INSERT INTO journal_entry_reversal_events
                                (id, created_at, updated_at, organization_id, journal_entry_id,
                                 sequence_number, request_id, event_type, reason, actor_id)
                            VALUES
                                ($1, NOW(), NOW(), $2, $3, 1, $4, 'REVERSAL_REQUESTED',
                                 'Integration-only request', $5),
                                ($6, NOW(), NOW(), $2, $3, 2, $4, 'REVERSAL_APPROVED',
                                 'Integration-only independent approval', $7)
                            """,
                            f"reversal-pair-requested-{suffix}",
                            organization_id,
                            original_id,
                            request_id,
                            requester_id,
                            f"reversal-pair-approved-{suffix}",
                            manager_id,
                        )
                        await connection.execute(
                            """
                            INSERT INTO journal_entries
                                (id, organization_id, fiscal_period_id, entry_date, description, status,
                                 idempotency_key, idempotency_hash, reversal_of_id, created_by,
                                 created_at, updated_at)
                            VALUES ($1, $2, $3, '2026-01-10', 'Wrong but balanced reversal',
                                    'DRAFT', $4, repeat('b', 64), $5, $6, NOW(), NOW())
                            """,
                            reversal_id,
                            organization_id,
                            fiscal_period_id,
                            f"reversal-key-{suffix}",
                            original_id,
                            manager_id,
                        )
                        await connection.execute(
                            """
                            INSERT INTO journal_entry_lines
                                (id, journal_entry_id, line_number, account_id, debit, credit, created_at, updated_at)
                            VALUES
                                ($1, $2, 1, $3, 0.00, 99.99, NOW(), NOW()),
                                ($4, $2, 2, $5, 99.99, 0.00, NOW(), NOW())
                            """,
                            f"reversal-pair-wrong-debit-{suffix}",
                            reversal_id,
                            debit_account_id,
                            f"reversal-pair-wrong-credit-{suffix}",
                            credit_account_id,
                        )
                        await connection.execute(
                            """
                            UPDATE journal_entries
                               SET status = 'POSTED',
                                   posted_at = TIMESTAMPTZ '2026-01-10 12:05:00+00',
                                   posted_by = $2
                             WHERE id = $1
                            """,
                            reversal_id,
                            manager_id,
                        )
                        await connection.execute(
                            """
                            INSERT INTO ledger_postings
                                (id, organization_id, fiscal_period_id, journal_entry_id,
                                 journal_entry_line_id, account_id, posting_date, line_number,
                                 description, debit, credit)
                            VALUES
                                ($1, $2, $3, $4, $5, $6, '2026-01-10', 1, 'integration-only', 0.00, 99.99),
                                ($7, $2, $3, $4, $8, $9, '2026-01-10', 2, 'integration-only', 99.99, 0.00)
                            """,
                            f"reversal-pair-wrong-posting-debit-{suffix}",
                            organization_id,
                            fiscal_period_id,
                            reversal_id,
                            f"reversal-pair-wrong-debit-{suffix}",
                            debit_account_id,
                            f"reversal-pair-wrong-posting-credit-{suffix}",
                            f"reversal-pair-wrong-credit-{suffix}",
                            credit_account_id,
                        )
                        await connection.execute(
                            "UPDATE journal_entries SET status = 'REVERSED' WHERE id = $1",
                            original_id,
                        )
                        await connection.execute(
                            "SET CONSTRAINTS trg_journal_reversal_status_integrity, "
                            "trg_journal_reversal_approval_pair_integrity IMMEDIATE"
                        )
                    raise AssertionError("A balanced but non-inverse reversal was accepted")
                except asyncpg.PostgresError as error:
                    assert error.sqlstate == "23514"

                source_status = await connection.fetchval(
                    "SELECT status::text FROM journal_entries WHERE id = $1",
                    original_id,
                )
                reversal_count = await connection.fetchval(
                    "SELECT count(*) FROM journal_entries WHERE reversal_of_id = $1",
                    original_id,
                )
                assert source_status == "POSTED"
                assert reversal_count == 0

                # Case 2: an approval event cannot commit without its posted
                # reversal and the matching REVERSED source transition.
                second_request_id = str(uuid4())
                try:
                    async with connection.transaction():
                        await connection.execute(
                            """
                            INSERT INTO journal_entry_reversal_events
                                (id, created_at, updated_at, organization_id, journal_entry_id,
                                 sequence_number, request_id, event_type, reason, actor_id)
                            VALUES
                                ($1, NOW(), NOW(), $2, $3, 1, $4, 'REVERSAL_REQUESTED',
                                 'Integration-only request', $5),
                                ($6, NOW(), NOW(), $2, $3, 2, $4, 'REVERSAL_APPROVED',
                                 'Integration-only independent approval', $7)
                            """,
                            f"reversal-pair-orphan-requested-{suffix}",
                            organization_id,
                            original_id,
                            second_request_id,
                            requester_id,
                            f"reversal-pair-orphan-approved-{suffix}",
                            manager_id,
                        )
                        await connection.execute(
                            "SET CONSTRAINTS trg_journal_reversal_approval_pair_integrity IMMEDIATE"
                        )
                    raise AssertionError("An approved reversal event without a reversal was accepted")
                except asyncpg.PostgresError as error:
                    assert error.sqlstate == "23514"

                source_status = await connection.fetchval(
                    "SELECT status::text FROM journal_entries WHERE id = $1",
                    original_id,
                )
                event_count = await connection.fetchval(
                    "SELECT count(*) FROM journal_entry_reversal_events WHERE journal_entry_id = $1",
                    original_id,
                )
                assert source_status == "POSTED"
                assert event_count == 0

                # Case 3: an exact reversal journal is still incomplete if its
                # immutable ledger projection omits even one source line.
                await connection.execute(
                    "SET CONSTRAINTS trg_journal_reversal_status_integrity, "
                    "trg_journal_reversal_approval_pair_integrity DEFERRED"
                )
                third_request_id = str(uuid4())
                incomplete_reversal_id = f"reversal-pair-incomplete-ledger-{suffix}"
                try:
                    async with connection.transaction():
                        await connection.execute(
                            """
                            INSERT INTO journal_entry_reversal_events
                                (id, created_at, updated_at, organization_id, journal_entry_id,
                                 sequence_number, request_id, event_type, reason, actor_id)
                            VALUES
                                ($1, NOW(), NOW(), $2, $3, 1, $4, 'REVERSAL_REQUESTED',
                                 'Integration-only request', $5),
                                ($6, NOW(), NOW(), $2, $3, 2, $4, 'REVERSAL_APPROVED',
                                 'Integration-only independent approval', $7)
                            """,
                            f"reversal-pair-ledger-requested-{suffix}",
                            organization_id,
                            original_id,
                            third_request_id,
                            requester_id,
                            f"reversal-pair-ledger-approved-{suffix}",
                            manager_id,
                        )
                        await connection.execute(
                            """
                            INSERT INTO journal_entries
                                (id, organization_id, fiscal_period_id, entry_date, description, status,
                                 idempotency_key, idempotency_hash, reversal_of_id, created_by,
                                 created_at, updated_at)
                            VALUES ($1, $2, $3, '2026-01-10', 'Exact reversal with incomplete ledger',
                                    'DRAFT', $4, repeat('c', 64), $5, $6, NOW(), NOW())
                            """,
                            incomplete_reversal_id,
                            organization_id,
                            fiscal_period_id,
                            f"incomplete-reversal-key-{suffix}",
                            original_id,
                            manager_id,
                        )
                        await connection.execute(
                            """
                            INSERT INTO journal_entry_lines
                                (id, journal_entry_id, line_number, account_id, debit, credit, created_at, updated_at)
                            VALUES
                                ($1, $2, 1, $3, 0.00, 100.00, NOW(), NOW()),
                                ($4, $2, 2, $5, 100.00, 0.00, NOW(), NOW())
                            """,
                            f"reversal-pair-ledger-line-debit-{suffix}",
                            incomplete_reversal_id,
                            debit_account_id,
                            f"reversal-pair-ledger-line-credit-{suffix}",
                            credit_account_id,
                        )
                        await connection.execute(
                            """
                            UPDATE journal_entries
                               SET status = 'POSTED',
                                   posted_at = TIMESTAMPTZ '2026-01-10 12:05:00+00',
                                   posted_by = $2
                             WHERE id = $1
                            """,
                            incomplete_reversal_id,
                            manager_id,
                        )
                        await connection.execute(
                            """
                            INSERT INTO ledger_postings
                                (id, organization_id, fiscal_period_id, journal_entry_id,
                                 journal_entry_line_id, account_id, posting_date, line_number,
                                 description, debit, credit)
                            VALUES
                                ($1, $2, $3, $4, $5, $6, '2026-01-10', 1,
                                 'integration-only', 0.00, 100.00)
                            """,
                            f"reversal-pair-incomplete-posting-{suffix}",
                            organization_id,
                            fiscal_period_id,
                            incomplete_reversal_id,
                            f"reversal-pair-ledger-line-debit-{suffix}",
                            debit_account_id,
                        )
                        await connection.execute(
                            "UPDATE journal_entries SET status = 'REVERSED' WHERE id = $1",
                            original_id,
                        )
                        await connection.execute(
                            "SET CONSTRAINTS trg_journal_reversal_status_integrity, "
                            "trg_journal_reversal_approval_pair_integrity IMMEDIATE"
                        )
                    raise AssertionError("A reversal with an incomplete ledger projection was accepted")
                except asyncpg.PostgresError as error:
                    assert error.sqlstate == "23514"

                source_status = await connection.fetchval(
                    "SELECT status::text FROM journal_entries WHERE id = $1",
                    original_id,
                )
                reversal_count = await connection.fetchval(
                    "SELECT count(*) FROM journal_entries WHERE reversal_of_id = $1",
                    original_id,
                )
                event_count = await connection.fetchval(
                    "SELECT count(*) FROM journal_entry_reversal_events WHERE journal_entry_id = $1",
                    original_id,
                )
                assert source_status == "POSTED"
                assert reversal_count == 0
                assert event_count == 0

                raise _RollbackFixture
        except _RollbackFixture:
            pass
    finally:
        await connection.close()
