import os
import uuid
from contextlib import asynccontextmanager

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


@asynccontextmanager
async def _isolated(conn: asyncpg.Connection):
    transaction = conn.transaction()
    await transaction.start()
    try:
        yield
    finally:
        await transaction.rollback()


async def _insert_user(conn: asyncpg.Connection, organization_id: str, role: str, label: str) -> str:
    user_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO users (id, email, full_name, hashed_password, is_active, is_superuser, created_at, updated_at)
        VALUES ($1, $2, $3, 'test-only-hash', true, false, now(), now())
        """,
        user_id,
        f"{label}-{user_id}@example.invalid",
        label,
    )
    await conn.execute(
        """
        INSERT INTO organization_memberships (
            id, user_id, organization_id, role, is_active, created_at, updated_at
        )
        VALUES ($1, $2, $3, $4, true, now(), now())
        """,
        str(uuid.uuid4()),
        user_id,
        organization_id,
        role,
    )
    return user_id


async def _fixture(conn: asyncpg.Connection) -> dict[str, str]:
    organization_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO organizations (id, name, is_active, functional_currency_code, created_at, updated_at)
        VALUES ($1, $2, true, 'XAF', now(), now())
        """,
        organization_id,
        f"ap-journal-draft-{organization_id}",
    )
    invoice_creator = await _insert_user(conn, organization_id, "ACCOUNTANT", "invoice-creator")
    invoice_approver = await _insert_user(conn, organization_id, "MANAGER", "invoice-approver")
    coding_creator = await _insert_user(conn, organization_id, "ACCOUNTANT", "coding-creator")
    coding_reviewer = await _insert_user(conn, organization_id, "MANAGER", "coding-reviewer")
    journal_creator = await _insert_user(conn, organization_id, "ACCOUNTANT", "journal-creator")

    supplier_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO suppliers (
            id, organization_id, code, legal_name, is_active,
            created_by, updated_by, created_at, updated_at
        )
        VALUES ($1, $2, $3, 'Integration supplier fixture', true, $4, $4, now(), now())
        """,
        supplier_id,
        organization_id,
        f"SUP-{supplier_id[:8].upper()}",
        invoice_creator,
    )

    invoice_id = str(uuid.uuid4())
    invoice_number = f"INV-{invoice_id[:8].upper()}"
    await conn.execute(
        """
        INSERT INTO supplier_invoices (
            id, organization_id, supplier_id, invoice_number, invoice_date, due_date,
            currency_code, subtotal, tax_amount, total_amount, description, status,
            created_by, updated_by, approved_by, approved_at, created_at, updated_at
        )
        VALUES (
            $1, $2, $3, $4, DATE '2026-11-01', DATE '2026-11-30',
            'XAF', 100.00, 18.00, 118.00, 'integration invoice fixture', 'DRAFT',
            $5, $5, NULL, NULL, now(), now()
        )
        """,
        invoice_id,
        organization_id,
        supplier_id,
        invoice_number,
        invoice_creator,
    )
    await conn.execute(
        """
        UPDATE supplier_invoices
           SET status = 'APPROVED', approved_by = $1, approved_at = now(), updated_by = $1
         WHERE organization_id = $2 AND id = $3
        """,
        invoice_approver,
        organization_id,
        invoice_id,
    )

    payable_account_id, debit_account_id, tax_account_id = (
        str(uuid.uuid4()),
        str(uuid.uuid4()),
        str(uuid.uuid4()),
    )
    for account_id, code, account_type in (
        (payable_account_id, "AP-PAYABLE", "PAYABLE_BUCKET"),
        (debit_account_id, "AP-EXPENSE", "OPERATING_BUCKET"),
        (tax_account_id, "AP-TAX", "TAX_BUCKET"),
    ):
        await conn.execute(
            """
            INSERT INTO accounts (
                id, organization_id, code, name, is_active, account_type,
                level, path, created_at, updated_at
            )
            VALUES ($1, $2, $3, $3, true, $4, 1, '/', now(), now())
            """,
            account_id,
            organization_id,
            code,
            account_type,
        )

    coding_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO supplier_invoice_accounting_codings (
            id, created_at, updated_at, organization_id, invoice_id, version,
            currency_code_snapshot, subtotal_snapshot, tax_amount_snapshot,
            total_amount_snapshot, payable_account_id, tax_component_account_id,
            status, idempotency_key, request_hash, created_by
        )
        VALUES ($1, now(), now(), $2, $3, 1, 'XAF', 100.00, 18.00, 118.00,
                $4, $5, 'DRAFT', $6, repeat('a', 64), $7)
        """,
        coding_id,
        organization_id,
        invoice_id,
        payable_account_id,
        tax_account_id,
        f"coding-{coding_id}",
        coding_creator,
    )
    await conn.execute(
        """
        INSERT INTO supplier_invoice_accounting_coding_lines (
            id, created_at, updated_at, organization_id, coding_id,
            line_number, account_id, amount, description
        )
        VALUES ($1, now(), now(), $2, $3, 1, $4, 100.00, 'manual subtotal allocation')
        """,
        str(uuid.uuid4()),
        organization_id,
        coding_id,
        debit_account_id,
    )
    await conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
    await conn.execute(
        """
        UPDATE supplier_invoice_accounting_codings
           SET status = 'APPROVED', decided_by = $1, decided_at = now()
         WHERE organization_id = $2 AND id = $3
        """,
        coding_reviewer,
        organization_id,
        coding_id,
    )

    fiscal_year_id = str(uuid.uuid4())
    fiscal_period_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO fiscal_years (
            id, name, start_date, end_date, organization_id, status, created_at, updated_at
        )
        VALUES ($1, '2026', DATE '2026-01-01', DATE '2026-12-31', $2, 'OPEN', now(), now())
        """,
        fiscal_year_id,
        organization_id,
    )
    await conn.execute(
        """
        INSERT INTO fiscal_periods (
            id, name, start_date, end_date, status, fiscal_year_id, organization_id, created_at, updated_at
        )
        VALUES ($1, 'November 2026', DATE '2026-11-01', DATE '2026-11-30', 'OPEN', $2, $3, now(), now())
        """,
        fiscal_period_id,
        fiscal_year_id,
        organization_id,
    )
    return {
        "organization_id": organization_id,
        "invoice_id": invoice_id,
        "invoice_number": invoice_number,
        "coding_id": coding_id,
        "fiscal_period_id": fiscal_period_id,
        "journal_creator": journal_creator,
        "invoice_approver": invoice_approver,
        "void_requester": coding_creator,
        "payable_account_id": payable_account_id,
        "debit_account_id": debit_account_id,
        "tax_account_id": tax_account_id,
    }


async def _insert_journal(
    conn: asyncpg.Connection,
    fixture: dict[str, str],
    *,
    journal_id: str,
    idempotency_key: str,
    debit_amount: str,
) -> None:
    await conn.execute(
        """
        INSERT INTO journal_entries (
            id, organization_id, fiscal_period_id, entry_date, reference, description,
            status, idempotency_key, idempotency_hash, created_by, created_at, updated_at
        )
        VALUES ($1, $2, $3, DATE '2026-11-15', $4, 'Supplier invoice draft fixture',
                'DRAFT', $5, repeat('c', 64), $6, now(), now())
        """,
        journal_id,
        fixture["organization_id"],
        fixture["fiscal_period_id"],
        fixture["invoice_number"],
        f"ap-invoice:{idempotency_key}",
        fixture["journal_creator"],
    )
    await conn.execute(
        """
        INSERT INTO journal_entry_lines (
            id, journal_entry_id, line_number, account_id, description, debit, credit,
            created_at, updated_at
        )
        VALUES
            ($1, $2, 1, $3, 'manual subtotal allocation', $4::numeric, 0, now(), now()),
            ($5, $2, 2, $6, 'manual tax component', 18.00, 0, now(), now()),
            ($7, $2, 3, $8, 'supplier payable', 0, 118.00, now(), now())
        """,
        str(uuid.uuid4()),
        journal_id,
        fixture["debit_account_id"],
        debit_amount,
        str(uuid.uuid4()),
        fixture["tax_account_id"],
        str(uuid.uuid4()),
        fixture["payable_account_id"],
    )


@pytest.mark.asyncio
async def test_supplier_invoice_journal_draft_requires_exact_coding_and_locks_source_records() -> None:
    conn = await _connection()
    try:
        async with _isolated(conn):
            fixture = await _fixture(conn)

            trigger_names = {
                row["tgname"]
                for row in await conn.fetch(
                    """
                    SELECT t.tgname
                      FROM pg_trigger t
                      JOIN pg_class c ON c.oid = t.tgrelid
                     WHERE c.relname IN (
                         'supplier_invoice_journal_drafts',
                         'journal_entries',
                         'journal_entry_lines'
                     )
                       AND NOT t.tgisinternal
                    """
                )
            }
            assert {
                "trg_ap_invoice_journal_draft_guard",
                "trg_ap_invoice_linked_journal_guard",
                "trg_ap_invoice_linked_line_guard",
            }.issubset(trigger_names)

            wrong_journal_id = str(uuid.uuid4())
            await _insert_journal(
                conn,
                fixture,
                journal_id=wrong_journal_id,
                idempotency_key="wrong",
                debit_amount="99.00",
            )
            with pytest.raises(asyncpg.PostgresError) as mismatch_error:
                async with conn.transaction():
                    await conn.execute(
                        """
                        INSERT INTO supplier_invoice_journal_drafts (
                            id, created_at, updated_at, organization_id, invoice_id, coding_id,
                            journal_entry_id, idempotency_key, request_hash, created_by
                        )
                        VALUES ($1, now(), now(), $2, $3, $4, $5, 'wrong', repeat('d', 64), $6)
                        """,
                        str(uuid.uuid4()),
                        fixture["organization_id"],
                        fixture["invoice_id"],
                        fixture["coding_id"],
                        wrong_journal_id,
                        fixture["journal_creator"],
                    )
            assert mismatch_error.value.sqlstate == "23514"
            assert "subtotal lines" in str(mismatch_error.value).lower()

            journal_id = str(uuid.uuid4())
            await _insert_journal(
                conn,
                fixture,
                journal_id=journal_id,
                idempotency_key="valid",
                debit_amount="100.00",
            )
            draft_id = str(uuid.uuid4())
            await conn.execute(
                """
                INSERT INTO supplier_invoice_journal_drafts (
                    id, created_at, updated_at, organization_id, invoice_id, coding_id,
                    journal_entry_id, idempotency_key, request_hash, created_by
                )
                VALUES ($1, now(), now(), $2, $3, $4, $5, 'valid', repeat('e', 64), $6)
                """,
                draft_id,
                fixture["organization_id"],
                fixture["invoice_id"],
                fixture["coding_id"],
                journal_id,
                fixture["journal_creator"],
            )
            persisted = await conn.fetchrow(
                """
                SELECT d.id, d.journal_entry_id, j.status::text AS journal_status,
                       count(l.id) AS line_count
                  FROM supplier_invoice_journal_drafts d
                  JOIN journal_entries j
                    ON j.organization_id = d.organization_id
                   AND j.id = d.journal_entry_id
                  JOIN journal_entry_lines l ON l.journal_entry_id = j.id
                 WHERE d.organization_id = $1 AND d.id = $2
                 GROUP BY d.id, d.journal_entry_id, j.status
                """,
                fixture["organization_id"],
                draft_id,
            )
            assert persisted["journal_entry_id"] == journal_id
            assert persisted["journal_status"] == "DRAFT"
            assert persisted["line_count"] == 3

            # The normal DRAFT -> POSTED transition remains possible while all
            # source accounts are active. Roll the savepoint back so the fixture
            # remains a DRAFT for the negative account-deactivation check below.
            class _RollbackPosting(Exception):
                pass

            try:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE journal_entries
                           SET status = 'POSTED',
                               posted_at = now(),
                               posted_by = $1
                         WHERE organization_id = $2 AND id = $3
                        """,
                        fixture["invoice_approver"],
                        fixture["organization_id"],
                        journal_id,
                    )
                    assert await conn.fetchval(
                        "SELECT status::text FROM journal_entries WHERE id = $1",
                        journal_id,
                    ) == "POSTED"
                    raise _RollbackPosting()
            except _RollbackPosting:
                pass
            assert await conn.fetchval(
                "SELECT status::text FROM journal_entries WHERE id = $1",
                journal_id,
            ) == "DRAFT"

            with pytest.raises(asyncpg.PostgresError) as link_error:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE supplier_invoice_journal_drafts
                           SET request_hash = repeat('f', 64)
                         WHERE organization_id = $1 AND id = $2
                        """,
                        fixture["organization_id"],
                        draft_id,
                    )
            assert link_error.value.sqlstate == "55000"

            with pytest.raises(asyncpg.PostgresError) as journal_error:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE journal_entries
                           SET description = 'tampered after source link'
                         WHERE organization_id = $1 AND id = $2
                        """,
                        fixture["organization_id"],
                        journal_id,
                    )
            assert journal_error.value.sqlstate == "55000"

            with pytest.raises(asyncpg.PostgresError) as line_error:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE journal_entry_lines
                           SET debit = 99.00
                         WHERE journal_entry_id = $1 AND line_number = 1
                        """,
                        journal_id,
                    )
            assert line_error.value.sqlstate == "55000"

            # A linked draft must not be posted after one of its explicitly
            # selected accounts has been deactivated. The trigger takes a
            # share lock, serializing this check with concurrent deactivation.
            await conn.execute(
                "UPDATE accounts SET is_active = false WHERE organization_id = $1 AND id = $2",
                fixture["organization_id"],
                fixture["debit_account_id"],
            )
            with pytest.raises(asyncpg.PostgresError) as inactive_account_error:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE journal_entries
                           SET status = 'POSTED',
                               posted_at = now(),
                               posted_by = $1
                         WHERE organization_id = $2 AND id = $3
                        """,
                        fixture["invoice_approver"],
                        fixture["organization_id"],
                        journal_id,
                    )
            assert inactive_account_error.value.sqlstate == "23514"
            assert "inactive" in str(inactive_account_error.value).lower()
            journal_status = await conn.fetchval(
                "SELECT status::text FROM journal_entries WHERE organization_id = $1 AND id = $2",
                fixture["organization_id"],
                journal_id,
            )
            assert journal_status == "DRAFT"

            with pytest.raises(asyncpg.PostgresError) as delete_error:
                async with conn.transaction():
                    await conn.execute(
                        "DELETE FROM supplier_invoice_journal_drafts WHERE id = $1",
                        draft_id,
                    )
            assert delete_error.value.sqlstate == "55000"
    finally:
        await conn.close()


async def _insert_source_draft(
    conn: asyncpg.Connection,
    fixture: dict[str, str],
    *,
    draft_id: str,
    journal_id: str,
    idempotency_key: str,
) -> None:
    await _insert_journal(
        conn,
        fixture,
        journal_id=journal_id,
        idempotency_key=idempotency_key,
        debit_amount="100.00",
    )
    await conn.execute(
        """
        INSERT INTO supplier_invoice_journal_drafts (
            id, created_at, updated_at, organization_id, invoice_id, coding_id,
            journal_entry_id, idempotency_key, request_hash, created_by
        )
        VALUES ($1, now(), now(), $2, $3, $4, $5, $6, repeat('e', 64), $7)
        """,
        draft_id,
        fixture["organization_id"],
        fixture["invoice_id"],
        fixture["coding_id"],
        journal_id,
        idempotency_key,
        fixture["journal_creator"],
    )


async def _insert_void_event(
    conn: asyncpg.Connection,
    fixture: dict[str, str],
    *,
    draft_id: str,
    sequence_number: int,
    request_id: str,
    event_type: str,
    reason: str,
    actor_id: str,
) -> str:
    event_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO supplier_invoice_journal_draft_void_events (
            id, created_at, updated_at, organization_id, draft_id,
            sequence_number, request_id, event_type, reason, actor_id
        )
        VALUES ($1, now(), now(), $2, $3, $4, $5, $6, $7, $8)
        """,
        event_id,
        fixture["organization_id"],
        draft_id,
        sequence_number,
        request_id,
        event_type,
        reason,
        actor_id,
    )
    return event_id


@pytest.mark.asyncio
async def test_void_approval_blocks_posting_and_allows_a_new_immutable_draft_version() -> None:
    conn = await _connection()
    try:
        async with _isolated(conn):
            fixture = await _fixture(conn)
            draft_id = str(uuid.uuid4())
            journal_id = str(uuid.uuid4())
            await _insert_source_draft(
                conn,
                fixture,
                draft_id=draft_id,
                journal_id=journal_id,
                idempotency_key="voidable-v1",
            )

            request_id = str(uuid.uuid4())
            request_event_id = await _insert_void_event(
                conn,
                fixture,
                draft_id=draft_id,
                sequence_number=1,
                request_id=request_id,
                event_type="VOID_REQUESTED",
                reason="The selected entry date requires correction",
                actor_id=fixture["void_requester"],
            )
            assert await conn.fetchval(
                """
                SELECT event_type FROM supplier_invoice_journal_draft_void_events
                 WHERE organization_id = $1 AND draft_id = $2
                 ORDER BY sequence_number DESC LIMIT 1
                """,
                fixture["organization_id"],
                draft_id,
            ) == "VOID_REQUESTED"

            with pytest.raises(asyncpg.PostgresError) as pending_error:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE journal_entries
                           SET status = 'POSTED', posted_at = now(), posted_by = $1
                         WHERE organization_id = $2 AND id = $3
                        """,
                        fixture["invoice_approver"],
                        fixture["organization_id"],
                        journal_id,
                    )
            assert pending_error.value.sqlstate == "23514"
            assert "void" in str(pending_error.value).lower()

            approval_event_id = await _insert_void_event(
                conn,
                fixture,
                draft_id=draft_id,
                sequence_number=2,
                request_id=request_id,
                event_type="VOID_APPROVED",
                reason="Approved for correction; retain the original audit trail",
                actor_id=fixture["invoice_approver"],
            )
            assert approval_event_id != request_event_id

            with pytest.raises(asyncpg.PostgresError) as approved_error:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE journal_entries
                           SET status = 'POSTED', posted_at = now(), posted_by = $1
                         WHERE organization_id = $2 AND id = $3
                        """,
                        fixture["invoice_approver"],
                        fixture["organization_id"],
                        journal_id,
                    )
            assert approved_error.value.sqlstate == "23514"
            assert "void" in str(approved_error.value).lower()

            replacement_draft_id = str(uuid.uuid4())
            replacement_journal_id = str(uuid.uuid4())
            await _insert_source_draft(
                conn,
                fixture,
                draft_id=replacement_draft_id,
                journal_id=replacement_journal_id,
                idempotency_key="voidable-v2",
            )

            rows = await conn.fetch(
                """
                SELECT d.id, j.status::text AS journal_status
                  FROM supplier_invoice_journal_drafts d
                  JOIN journal_entries j
                    ON j.organization_id = d.organization_id
                   AND j.id = d.journal_entry_id
                 WHERE d.organization_id = $1 AND d.invoice_id = $2
                 ORDER BY d.created_at, d.id
                """,
                fixture["organization_id"],
                fixture["invoice_id"],
            )
            assert len(rows) == 2
            assert {row["id"] for row in rows} == {draft_id, replacement_draft_id}
            assert all(row["journal_status"] == "DRAFT" for row in rows)

            with pytest.raises(asyncpg.PostgresError) as immutable_error:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE supplier_invoice_journal_draft_void_events
                           SET reason = 'rewritten'
                         WHERE organization_id = $1 AND id = $2
                        """,
                        fixture["organization_id"],
                        approval_event_id,
                    )
            assert immutable_error.value.sqlstate == "55000"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_void_rejection_restores_draft_posting_eligibility_but_not_self_approval() -> None:
    conn = await _connection()
    try:
        async with _isolated(conn):
            fixture = await _fixture(conn)
            draft_id = str(uuid.uuid4())
            journal_id = str(uuid.uuid4())
            await _insert_source_draft(
                conn,
                fixture,
                draft_id=draft_id,
                journal_id=journal_id,
                idempotency_key="reject-void",
            )
            request_id = str(uuid.uuid4())
            await _insert_void_event(
                conn,
                fixture,
                draft_id=draft_id,
                sequence_number=1,
                request_id=request_id,
                event_type="VOID_REQUESTED",
                reason="Request review of the draft",
                actor_id=fixture["void_requester"],
            )

            with pytest.raises(asyncpg.PostgresError) as self_decision_error:
                async with conn.transaction():
                    await _insert_void_event(
                        conn,
                        fixture,
                        draft_id=draft_id,
                        sequence_number=2,
                        request_id=request_id,
                        event_type="VOID_REJECTED",
                        reason="Requester cannot decide their own request",
                        actor_id=fixture["void_requester"],
                    )
            assert self_decision_error.value.sqlstate == "23514"

            await _insert_void_event(
                conn,
                fixture,
                draft_id=draft_id,
                sequence_number=2,
                request_id=request_id,
                event_type="VOID_REJECTED",
                reason="The proposed correction is not justified",
                actor_id=fixture["invoice_approver"],
            )
            assert await conn.fetchval(
                """
                SELECT event_type FROM supplier_invoice_journal_draft_void_events
                 WHERE organization_id = $1 AND draft_id = $2
                 ORDER BY sequence_number DESC LIMIT 1
                """,
                fixture["organization_id"],
                draft_id,
            ) == "VOID_REJECTED"

            # The database guard allows the ordinary posting transition after
            # a rejection. Roll back the savepoint: this test does not create
            # LedgerPosting rows or claim that the journal was actually posted.
            class _RollbackPosting(Exception):
                pass

            try:
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE journal_entries
                           SET status = 'POSTED', posted_at = now(), posted_by = $1
                         WHERE organization_id = $2 AND id = $3
                        """,
                        fixture["invoice_approver"],
                        fixture["organization_id"],
                        journal_id,
                    )
                    assert await conn.fetchval(
                        "SELECT status::text FROM journal_entries WHERE id = $1",
                        journal_id,
                    ) == "POSTED"
                    raise _RollbackPosting()
            except _RollbackPosting:
                pass

            assert await conn.fetchval(
                "SELECT status::text FROM journal_entries WHERE id = $1",
                journal_id,
            ) == "DRAFT"
    finally:
        await conn.close()
