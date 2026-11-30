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


async def _ap_posting_fixture(session):
    from datetime import date, datetime, timezone
    from decimal import Decimal
    from uuid import uuid4

    from app.core.enums.accounting import FiscalPeriodStatus, FiscalYearStatus
    from app.models.accounting.account import Account
    from app.models.accounting.fiscal_period import FiscalPeriod
    from app.models.accounting.fiscal_year import FiscalYear
    from app.models.membership import OrganizationMembership
    from app.models.organization import Organization
    from app.models.supplier import Supplier
    from app.models.supplier_invoice import SupplierInvoice, SupplierInvoiceStatus
    from app.models.supplier_invoice_accounting_coding import (
        SupplierInvoiceAccountingCoding,
        SupplierInvoiceAccountingCodingLine,
    )
    from app.models.user import User

    organization_id = str(uuid4())
    now = datetime.now(timezone.utc)
    organization = Organization(
        id=organization_id,
        name=f"ap-posting-{organization_id}",
        is_active=True,
        functional_currency_code="XAF",
    )
    role_by_key = {
        "invoice_creator": "ACCOUNTANT",
        "invoice_approver": "MANAGER",
        "coding_creator": "ACCOUNTANT",
        "coding_reviewer": "MANAGER",
        "journal_creator": "ACCOUNTANT",
        "void_requester": "ACCOUNTANT",
        "void_decider": "MANAGER",
        "poster": "ACCOUNTANT",
    }
    users = {
        key: User(
            id=str(uuid4()),
            email=f"{key}-{organization_id}@example.invalid",
            full_name=key.replace("_", " ").title(),
            hashed_password="integration-only",
            is_active=True,
            is_superuser=False,
        )
        for key in role_by_key
    }
    session.add(organization)
    session.add_all(users.values())
    await session.flush()
    session.add_all(
        [
            OrganizationMembership(
                user_id=user.id,
                organization_id=organization_id,
                role=role_by_key[key],
                is_active=True,
            )
            for key, user in users.items()
        ]
    )
    await session.flush()

    supplier_id = str(uuid4())
    supplier = Supplier(
        id=supplier_id,
        organization_id=organization_id,
        code=f"SUP-{organization_id[:8].upper()}",
        legal_name="PostgreSQL integration supplier",
        is_active=True,
        created_by=users["invoice_creator"].id,
        updated_by=users["invoice_creator"].id,
    )
    invoice_id = str(uuid4())
    invoice = SupplierInvoice(
        id=invoice_id,
        organization_id=organization_id,
        supplier_id=supplier_id,
        invoice_number=f"INV-{organization_id[:8].upper()}",
        invoice_date=date(2026, 11, 1),
        due_date=date(2026, 11, 30),
        currency_code="XAF",
        subtotal=Decimal("100.00"),
        tax_amount=Decimal("18.00"),
        total_amount=Decimal("118.00"),
        description="PostgreSQL integration fixture",
        status=SupplierInvoiceStatus.DRAFT,
        created_by=users["invoice_creator"].id,
        updated_by=users["invoice_creator"].id,
    )
    payable_id, debit_id, tax_id = str(uuid4()), str(uuid4()), str(uuid4())
    accounts = [
        Account(
            id=payable_id,
            organization_id=organization_id,
            code=f"AP-P-{organization_id[:5].upper()}",
            name="Supplier payable fixture",
            account_type="PAYABLE_BUCKET",
            is_active=True,
            level=1,
            path="/",
        ),
        Account(
            id=debit_id,
            organization_id=organization_id,
            code=f"AP-E-{organization_id[:5].upper()}",
            name="Expense allocation fixture",
            account_type="OPERATING_BUCKET",
            is_active=True,
            level=1,
            path="/",
        ),
        Account(
            id=tax_id,
            organization_id=organization_id,
            code=f"AP-T-{organization_id[:5].upper()}",
            name="Tax component fixture",
            account_type="TAX_BUCKET",
            is_active=True,
            level=1,
            path="/",
        ),
    ]
    fiscal_year_id, fiscal_period_id = str(uuid4()), str(uuid4())
    fiscal_year = FiscalYear(
        id=fiscal_year_id,
        organization_id=organization_id,
        name="2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        status=FiscalYearStatus.OPEN,
    )
    fiscal_period = FiscalPeriod(
        id=fiscal_period_id,
        organization_id=organization_id,
        fiscal_year_id=fiscal_year_id,
        name="November 2026",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 30),
        status=FiscalPeriodStatus.OPEN,
    )
    session.add_all([supplier, invoice, *accounts, fiscal_year, fiscal_period])
    await session.flush()

    invoice.status = SupplierInvoiceStatus.APPROVED
    invoice.approved_by = users["invoice_approver"].id
    invoice.approved_at = now
    invoice.updated_by = users["invoice_approver"].id
    await session.flush()

    coding_id = str(uuid4())
    coding = SupplierInvoiceAccountingCoding(
        id=coding_id,
        organization_id=organization_id,
        invoice_id=invoice_id,
        version=1,
        currency_code_snapshot="XAF",
        subtotal_snapshot=Decimal("100.00"),
        tax_amount_snapshot=Decimal("18.00"),
        total_amount_snapshot=Decimal("118.00"),
        payable_account_id=payable_id,
        tax_component_account_id=tax_id,
        status="DRAFT",
        idempotency_key=f"coding-{coding_id}",
        request_hash="a" * 64,
        created_by=users["coding_creator"].id,
    )
    session.add(coding)
    await session.flush()
    session.add(
        SupplierInvoiceAccountingCodingLine(
            id=str(uuid4()),
            organization_id=organization_id,
            coding_id=coding_id,
            line_number=1,
            account_id=debit_id,
            amount=Decimal("100.00"),
            description="Manually approved subtotal allocation",
        )
    )
    await session.flush()
    coding.status = "APPROVED"
    coding.decided_by = users["coding_reviewer"].id
    coding.decided_at = now
    await session.flush()

    return {
        "organization_id": organization_id,
        "invoice_id": invoice_id,
        "coding_id": coding_id,
        "fiscal_period_id": fiscal_period_id,
        "users": {key: user.id for key, user in users.items()},
        "account_ids": {"payable": payable_id, "debit": debit_id, "tax": tax_id},
    }


async def _open_ap_posting_session():
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")
    database_uri = (
        f"postgresql+asyncpg://{os.getenv('POSTGRES_USER', 'fip_user')}"
        f":{os.getenv('POSTGRES_PASSWORD', 'fip_password')}@{server}"
        f":{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'fip_db')}"
    )
    engine = create_async_engine(database_uri, pool_pre_ping=True)
    connection = await engine.connect()
    transaction = await connection.begin()
    session = AsyncSession(
        bind=connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    return engine, connection, transaction, session


@pytest.mark.asyncio
async def test_supplier_invoice_draft_posts_real_ledger_rows_after_void_rejection_and_retry_is_idempotent():
    from datetime import date
    from decimal import Decimal

    from sqlalchemy import func, select

    from app.models.audit.audit_log import AuditLog
    from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
    from app.models.accounting.ledger_posting import LedgerPosting
    from app.schemas.supplier_invoice_journal_draft import SupplierInvoiceJournalDraftCreate
    from app.services.accounting.journal_entry_service import JournalEntryService
    from app.services.supplier_invoice_journal_draft_service import SupplierInvoiceJournalDraftService

    engine, connection, transaction, session = await _open_ap_posting_session()
    try:
        fixture = await _ap_posting_fixture(session)
        organization_id = fixture["organization_id"]
        users = fixture["users"]
        draft_service = SupplierInvoiceJournalDraftService(session)
        draft = await draft_service.create_draft(
            organization_id,
            users["journal_creator"],
            fixture["invoice_id"],
            "ap-post-after-rejected-void",
            SupplierInvoiceJournalDraftCreate(
                coding_id=fixture["coding_id"],
                fiscal_period_id=fixture["fiscal_period_id"],
                entry_date=date(2026, 11, 15),
            ),
        )
        await draft_service.request_void(
            organization_id,
            users["void_requester"],
            fixture["invoice_id"],
            draft.id,
            "Review the entry date before posting",
        )
        rejected = await draft_service.decide_void(
            organization_id,
            users["void_decider"],
            fixture["invoice_id"],
            draft.id,
            approve=False,
            reason="The original date is supported; retain this draft",
        )
        assert rejected.event_type == "VOID_REJECTED"

        journal_service = JournalEntryService(session)
        posted = await journal_service.post(
            organization_id,
            draft.journal_entry_id,
            users["poster"],
        )
        assert posted.status == JournalEntryStatus.POSTED
        assert posted.posted_by == users["poster"]

        postings = list(
            await session.scalars(
                select(LedgerPosting)
                .where(
                    LedgerPosting.organization_id == organization_id,
                    LedgerPosting.journal_entry_id == draft.journal_entry_id,
                )
                .order_by(LedgerPosting.line_number)
            )
        )
        assert len(postings) == 3
        assert sum((Decimal(row.debit) for row in postings), Decimal("0.00")) == Decimal("118.00")
        assert sum((Decimal(row.credit) for row in postings), Decimal("0.00")) == Decimal("118.00")
        assert [row.account_id for row in postings] == [
            fixture["account_ids"]["debit"],
            fixture["account_ids"]["tax"],
            fixture["account_ids"]["payable"],
        ]

        retry = await journal_service.post(
            organization_id,
            draft.journal_entry_id,
            users["poster"],
        )
        assert retry.status == JournalEntryStatus.POSTED
        assert retry.posted_by == users["poster"]
        assert await session.scalar(
            select(func.count(LedgerPosting.id)).where(
                LedgerPosting.organization_id == organization_id,
                LedgerPosting.journal_entry_id == draft.journal_entry_id,
            )
        ) == 3

        audit_rows = list(
            await session.scalars(
                select(AuditLog)
                .where(AuditLog.organization_id == organization_id)
                .order_by(AuditLog.sequence_no)
            )
        )
        assert [row.action for row in audit_rows] == [
            "JOURNAL_ENTRY_CREATED",
            "SUPPLIER_INVOICE_JOURNAL_DRAFT_CREATED",
            "SUPPLIER_INVOICE_JOURNAL_DRAFT_VOID_REQUESTED",
            "SUPPLIER_INVOICE_JOURNAL_DRAFT_VOID_REJECTED",
            "JOURNAL_ENTRY_POSTED",
        ]
        assert all(
            current.previous_hash == previous.record_hash
            for previous, current in zip(audit_rows, audit_rows[1:])
        )
        persisted = await session.get(JournalEntry, draft.journal_entry_id)
        assert persisted is not None
        assert persisted.status == JournalEntryStatus.POSTED
    finally:
        await session.close()
        await transaction.rollback()
        await connection.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_supplier_invoice_draft_post_service_rejects_pending_and_approved_voids():
    from datetime import date
    from sqlalchemy import func, select
    from fastapi import HTTPException

    from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
    from app.models.accounting.ledger_posting import LedgerPosting
    from app.schemas.supplier_invoice_journal_draft import SupplierInvoiceJournalDraftCreate
    from app.services.accounting.journal_entry_service import JournalEntryService
    from app.services.supplier_invoice_journal_draft_service import SupplierInvoiceJournalDraftService

    engine, connection, transaction, session = await _open_ap_posting_session()
    try:
        fixture = await _ap_posting_fixture(session)
        organization_id = fixture["organization_id"]
        users = fixture["users"]
        draft_service = SupplierInvoiceJournalDraftService(session)
        draft = await draft_service.create_draft(
            organization_id,
            users["journal_creator"],
            fixture["invoice_id"],
            "ap-post-blocked-by-void",
            SupplierInvoiceJournalDraftCreate(
                coding_id=fixture["coding_id"],
                fiscal_period_id=fixture["fiscal_period_id"],
                entry_date=date(2026, 11, 15),
            ),
        )
        # The failed posting call rolls back its savepoint and expires ORM state;
        # retain scalar identifiers before invoking that negative path.
        draft_id = draft.id
        journal_entry_id = draft.journal_entry_id
        await draft_service.request_void(
            organization_id,
            users["void_requester"],
            fixture["invoice_id"],
            draft_id,
            "Do not post while the correction request is pending",
        )
        journal_service = JournalEntryService(session)
        with pytest.raises(HTTPException) as pending_error:
            await journal_service.post(organization_id, journal_entry_id, users["poster"])
        assert pending_error.value.status_code == 409

        approved = await draft_service.decide_void(
            organization_id,
            users["void_decider"],
            fixture["invoice_id"],
            draft_id,
            approve=True,
            reason="The original draft is voided",
        )
        assert approved.event_type == "VOID_APPROVED"
        with pytest.raises(HTTPException) as approved_error:
            await journal_service.post(organization_id, journal_entry_id, users["poster"])
        assert approved_error.value.status_code == 409

        persisted = await session.get(JournalEntry, journal_entry_id)
        assert persisted is not None
        assert persisted.status == JournalEntryStatus.DRAFT
        assert await session.scalar(
            select(func.count(LedgerPosting.id)).where(
                LedgerPosting.organization_id == organization_id,
                LedgerPosting.journal_entry_id == journal_entry_id,
            )
        ) == 0
    finally:
        await session.close()
        await transaction.rollback()
        await connection.close()
        await engine.dispose()


@pytest.mark.asyncio
async def test_supplier_invoice_journal_lifecycle_is_enforced_through_authenticated_api():
    import httpx
    from decimal import Decimal

    from sqlalchemy import func, select

    from app.api.dependencies import get_db
    from app.core.security import create_access_token
    from app.main import create_application
    from app.models.accounting.journal_entry import JournalEntry
    from app.models.accounting.ledger_posting import LedgerPosting
    from app.models.audit.audit_log import AuditLog
    from app.models.membership import OrganizationMembership
    from app.models.organization import Organization
    from app.models.user import User

    engine, connection, transaction, session = await _open_ap_posting_session()
    application = create_application()

    async def override_get_db():
        yield session

    application.dependency_overrides[get_db] = override_get_db

    try:
        fixture = await _ap_posting_fixture(session)
        organization_id = fixture["organization_id"]
        other_organization_id = str(uuid.uuid4())
        other_actor_id = str(uuid.uuid4())
        session.add_all(
            [
                Organization(
                    id=other_organization_id,
                    name=f"ap-api-other-{other_organization_id}",
                    is_active=True,
                ),
                User(
                    id=other_actor_id,
                    email=f"ap-api-other-{other_actor_id}@example.invalid",
                    full_name="Other tenant reader",
                    hashed_password="integration-only",
                    is_active=True,
                    is_superuser=False,
                ),
            ]
        )
        await session.flush()
        session.add(
            OrganizationMembership(
                user_id=other_actor_id,
                organization_id=other_organization_id,
                role="MANAGER",
                is_active=True,
            )
        )
        await session.flush()

        tokens = {
            key: create_access_token(user_id, organization_id)
            for key, user_id in fixture["users"].items()
        }
        other_tenant_token = create_access_token(other_actor_id, other_organization_id)

        def auth(actor_key: str) -> dict[str, str]:
            return {"Authorization": f"Bearer {tokens[actor_key]}"}

        invoice_url = f"/api/v1/supplier-invoices/{fixture['invoice_id']}"
        draft_url = f"{invoice_url}/accounting-journal-draft"
        payload = {
            "coding_id": fixture["coding_id"],
            "fiscal_period_id": fixture["fiscal_period_id"],
            "entry_date": "2026-11-15",
        }
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            unauthenticated = await client.get(draft_url)
            assert unauthenticated.status_code == 401

            manager_create = await client.post(
                draft_url,
                json=payload,
                headers={**auth("invoice_approver"), "Idempotency-Key": "manager-forbidden"},
            )
            assert manager_create.status_code == 403

            missing_idempotency_key = await client.post(
                draft_url,
                json=payload,
                headers=auth("journal_creator"),
            )
            assert missing_idempotency_key.status_code == 422

            create_headers = {
                **auth("journal_creator"),
                "Idempotency-Key": "api-ap-journal-draft-1",
            }
            created_response = await client.post(
                draft_url,
                json=payload,
                headers=create_headers,
            )
            assert created_response.status_code == 201, created_response.text
            created = created_response.json()
            draft_id = created["id"]
            journal_entry_id = created["journal_entry_id"]
            assert created["organization_id"] == organization_id
            assert created["invoice_id"] == fixture["invoice_id"]
            assert created["journal_entry"]["status"] == "DRAFT"

            exact_retry = await client.post(
                draft_url,
                json=payload,
                headers=create_headers,
            )
            assert exact_retry.status_code == 201, exact_retry.text
            assert exact_retry.json()["id"] == draft_id
            assert exact_retry.json()["journal_entry_id"] == journal_entry_id

            conflicting_retry = await client.post(
                draft_url,
                json={**payload, "entry_date": "2026-11-16"},
                headers=create_headers,
            )
            assert conflicting_retry.status_code == 409

            manager_read = await client.get(
                draft_url,
                headers=auth("invoice_approver"),
            )
            assert manager_read.status_code == 200, manager_read.text
            assert manager_read.json()["id"] == draft_id

            other_tenant_read = await client.get(
                draft_url,
                headers={"Authorization": f"Bearer {other_tenant_token}"},
            )
            assert other_tenant_read.status_code == 404

            journal_post_url = f"/api/v1/accounting/journal-entries/{journal_entry_id}/post"
            creator_post = await client.post(
                journal_post_url,
                headers=auth("journal_creator"),
            )
            assert creator_post.status_code == 403
            assert "creator cannot post" in creator_post.json()["detail"].lower()

            manager_post = await client.post(
                journal_post_url,
                headers=auth("invoice_approver"),
            )
            assert manager_post.status_code == 403

            void_base_url = f"{draft_url}/{draft_id}"
            void_request = await client.post(
                f"{void_base_url}/void-request",
                json={"reason": "Review the posting date before final posting"},
                headers=auth("void_requester"),
            )
            assert void_request.status_code == 201, void_request.text
            assert void_request.json()["event_type"] == "VOID_REQUESTED"

            pending_post = await client.post(
                journal_post_url,
                headers=auth("poster"),
            )
            assert pending_post.status_code == 409

            rejected_void = await client.post(
                f"{void_base_url}/void-decision",
                json={
                    "approve": False,
                    "reason": "The source date is supported; retain the draft",
                },
                headers=auth("void_decider"),
            )
            assert rejected_void.status_code == 200, rejected_void.text
            assert rejected_void.json()["event_type"] == "VOID_REJECTED"

            lifecycle = await client.get(
                f"{void_base_url}/void-lifecycle",
                headers=auth("invoice_approver"),
            )
            assert lifecycle.status_code == 200, lifecycle.text
            assert [event["event_type"] for event in lifecycle.json()["events"]] == [
                "VOID_REQUESTED",
                "VOID_REJECTED",
            ]

            posted_response = await client.post(
                journal_post_url,
                headers=auth("poster"),
            )
            assert posted_response.status_code == 200, posted_response.text
            posted = posted_response.json()
            assert posted["status"] == "POSTED"
            assert posted["posted_by"] == fixture["users"]["poster"]

            posting_retry = await client.post(
                journal_post_url,
                headers=auth("poster"),
            )
            assert posting_retry.status_code == 200, posting_retry.text
            assert posting_retry.json()["status"] == "POSTED"
            assert posting_retry.json()["posted_by"] == fixture["users"]["poster"]

            journal_read = await client.get(
                f"/api/v1/accounting/journal-entries/{journal_entry_id}",
                headers=auth("invoice_approver"),
            )
            assert journal_read.status_code == 200, journal_read.text
            assert journal_read.json()["status"] == "POSTED"

        postings = list(
            await session.scalars(
                select(LedgerPosting)
                .where(
                    LedgerPosting.organization_id == organization_id,
                    LedgerPosting.journal_entry_id == journal_entry_id,
                )
                .order_by(LedgerPosting.line_number)
            )
        )
        assert len(postings) == 3
        assert sum((Decimal(row.debit) for row in postings), Decimal("0.00")) == Decimal("118.00")
        assert sum((Decimal(row.credit) for row in postings), Decimal("0.00")) == Decimal("118.00")

        persisted_entry = await session.get(JournalEntry, journal_entry_id)
        assert persisted_entry is not None
        assert persisted_entry.status.value == "POSTED"
        assert persisted_entry.posted_by == fixture["users"]["poster"]

        audit_rows = list(
            await session.scalars(
                select(AuditLog)
                .where(AuditLog.organization_id == organization_id)
                .order_by(AuditLog.sequence_no)
            )
        )
        assert [row.action for row in audit_rows] == [
            "JOURNAL_ENTRY_CREATED",
            "SUPPLIER_INVOICE_JOURNAL_DRAFT_CREATED",
            "SUPPLIER_INVOICE_JOURNAL_DRAFT_VOID_REQUESTED",
            "SUPPLIER_INVOICE_JOURNAL_DRAFT_VOID_REJECTED",
            "JOURNAL_ENTRY_POSTED",
        ]
        assert all(
            current.previous_hash == previous.record_hash
            for previous, current in zip(audit_rows, audit_rows[1:])
        )
    finally:
        application.dependency_overrides.clear()
        await session.close()
        await transaction.rollback()
        await connection.close()
        await engine.dispose()


async def _ap_invoice_http_lifecycle_fixture(session):
    from datetime import date
    from uuid import uuid4

    from app.core.enums.accounting import FiscalPeriodStatus, FiscalYearStatus
    from app.models.accounting.account import Account
    from app.models.accounting.fiscal_period import FiscalPeriod
    from app.models.accounting.fiscal_year import FiscalYear
    from app.models.membership import OrganizationMembership
    from app.models.organization import Organization
    from app.models.supplier import Supplier
    from app.models.user import User

    organization_id = str(uuid4())
    organization = Organization(
        id=organization_id,
        name=f"ap-http-e2e-{organization_id}",
        is_active=True,
        functional_currency_code="XAF",
    )
    role_by_key = {
        "invoice_creator": "ACCOUNTANT",
        "invoice_approver": "MANAGER",
        "coding_creator": "ACCOUNTANT",
        "coding_reviewer": "MANAGER",
        "journal_creator": "ACCOUNTANT",
        "poster": "ACCOUNTANT",
    }
    users = {
        key: User(
            id=str(uuid4()),
            email=f"{key}-{organization_id}@example.invalid",
            full_name=key.replace("_", " ").title(),
            hashed_password="integration-only",
            is_active=True,
            is_superuser=False,
        )
        for key in role_by_key
    }
    session.add(organization)
    session.add_all(users.values())
    await session.flush()

    session.add_all(
        [
            OrganizationMembership(
                user_id=user.id,
                organization_id=organization_id,
                role=role_by_key[key],
                is_active=True,
            )
            for key, user in users.items()
        ]
    )
    supplier_id = str(uuid4())
    supplier = Supplier(
        id=supplier_id,
        organization_id=organization_id,
        code=f"SUP-{organization_id[:8].upper()}",
        legal_name="HTTP lifecycle integration supplier",
        is_active=True,
        created_by=users["invoice_creator"].id,
        updated_by=users["invoice_creator"].id,
    )

    payable_account_id, debit_account_id, tax_account_id = (
        str(uuid4()),
        str(uuid4()),
        str(uuid4()),
    )
    accounts = [
        Account(
            id=payable_account_id,
            organization_id=organization_id,
            code=f"AP-P-{organization_id[:5].upper()}",
            name="Supplier payable test account",
            account_type="PAYABLE_BUCKET",
            is_active=True,
            level=1,
            path="/",
        ),
        Account(
            id=debit_account_id,
            organization_id=organization_id,
            code=f"AP-E-{organization_id[:5].upper()}",
            name="Manual debit allocation test account",
            account_type="OPERATING_BUCKET",
            is_active=True,
            level=1,
            path="/",
        ),
        Account(
            id=tax_account_id,
            organization_id=organization_id,
            code=f"AP-T-{organization_id[:5].upper()}",
            name="Explicit tax component test account",
            account_type="TAX_BUCKET",
            is_active=True,
            level=1,
            path="/",
        ),
    ]

    fiscal_year_id = str(uuid4())
    fiscal_period_id = str(uuid4())
    fiscal_year = FiscalYear(
        id=fiscal_year_id,
        organization_id=organization_id,
        name="2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        status=FiscalYearStatus.OPEN,
    )
    fiscal_period = FiscalPeriod(
        id=fiscal_period_id,
        organization_id=organization_id,
        fiscal_year_id=fiscal_year_id,
        name="November 2026",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 30),
        status=FiscalPeriodStatus.OPEN,
    )
    session.add_all([supplier, *accounts, fiscal_year, fiscal_period])
    await session.flush()

    return {
        "organization_id": organization_id,
        "supplier_id": supplier_id,
        "fiscal_period_id": fiscal_period_id,
        "users": {key: user.id for key, user in users.items()},
        "accounts": {
            "payable": payable_account_id,
            "debit": debit_account_id,
            "tax": tax_account_id,
        },
    }


@pytest.mark.asyncio
async def test_supplier_invoice_to_posted_ledger_completes_through_authenticated_http_api():
    import httpx
    from decimal import Decimal

    from sqlalchemy import func, select

    from app.api.dependencies import get_db
    from app.core.security import create_access_token
    from app.main import create_application
    from app.models.accounting.journal_entry import JournalEntry
    from app.models.accounting.ledger_posting import LedgerPosting
    from app.models.audit.audit_log import AuditLog
    from app.models.supplier_invoice_journal_draft import SupplierInvoiceJournalDraft

    engine, connection, transaction, session = await _open_ap_posting_session()
    application = create_application()

    async def override_get_db():
        yield session

    application.dependency_overrides[get_db] = override_get_db

    try:
        fixture = await _ap_invoice_http_lifecycle_fixture(session)
        organization_id = fixture["organization_id"]
        users = fixture["users"]
        tokens = {
            key: create_access_token(user_id, organization_id)
            for key, user_id in users.items()
        }

        def auth(actor_key: str) -> dict[str, str]:
            return {"Authorization": f"Bearer {tokens[actor_key]}"}

        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            invoice_payload = {
                "supplier_id": fixture["supplier_id"],
                "invoice_number": f"HTTP-E2E-{organization_id[:8].upper()}",
                "invoice_date": "2026-11-01",
                "due_date": "2026-11-30",
                "currency_code": "XAF",
                "subtotal": "100.00",
                "tax_amount": "18.00",
                "total_amount": "118.00",
                "description": "Disposable integration fixture for the full HTTP workflow",
            }
            invoice_created = await client.post(
                "/api/v1/supplier-invoices/",
                json=invoice_payload,
                headers=auth("invoice_creator"),
            )
            assert invoice_created.status_code == 201, invoice_created.text
            invoice = invoice_created.json()
            invoice_id = invoice["id"]
            assert invoice["status"] == "DRAFT"
            assert invoice["created_by"] == users["invoice_creator"]

            creator_self_approval = await client.post(
                f"/api/v1/supplier-invoices/{invoice_id}/approve",
                headers=auth("invoice_creator"),
            )
            assert creator_self_approval.status_code == 403

            invoice_approved = await client.post(
                f"/api/v1/supplier-invoices/{invoice_id}/approve",
                headers=auth("invoice_approver"),
            )
            assert invoice_approved.status_code == 200, invoice_approved.text
            assert invoice_approved.json()["status"] == "APPROVED"
            assert invoice_approved.json()["approved_by"] == users["invoice_approver"]

            coding_url = f"/api/v1/supplier-invoices/{invoice_id}/accounting-coding"
            coding_payload = {
                "payable_account_id": fixture["accounts"]["payable"],
                "tax_component_account_id": fixture["accounts"]["tax"],
                "debit_allocations": [
                    {
                        "account_id": fixture["accounts"]["debit"],
                        "amount": "100.00",
                        "description": "Explicitly selected subtotal allocation",
                    }
                ],
            }
            coding_created = await client.post(
                coding_url,
                json=coding_payload,
                headers={
                    **auth("coding_creator"),
                    "Idempotency-Key": "full-http-coding-v1",
                },
            )
            assert coding_created.status_code == 201, coding_created.text
            coding = coding_created.json()
            coding_id = coding["id"]
            assert coding["status"] == "DRAFT"
            assert coding["created_by"] == users["coding_creator"]
            assert len(coding["lines"]) == 1
            assert Decimal(coding["lines"][0]["amount"]) == Decimal("100.00")

            coding_self_approval = await client.post(
                f"{coding_url}/{coding_id}/approve",
                json={"reason": "Self-review must be rejected"},
                headers=auth("coding_creator"),
            )
            assert coding_self_approval.status_code == 403

            coding_approved = await client.post(
                f"{coding_url}/{coding_id}/approve",
                json={"reason": "Independent review of explicit account selections"},
                headers=auth("coding_reviewer"),
            )
            assert coding_approved.status_code == 200, coding_approved.text
            assert coding_approved.json()["status"] == "APPROVED"
            assert coding_approved.json()["decided_by"] == users["coding_reviewer"]

            coding_read = await client.get(coding_url, headers=auth("coding_reviewer"))
            assert coding_read.status_code == 200, coding_read.text
            assert coding_read.json()["id"] == coding_id
            assert coding_read.json()["status"] == "APPROVED"

            draft_url = f"/api/v1/supplier-invoices/{invoice_id}/accounting-journal-draft"
            draft_payload = {
                "coding_id": coding_id,
                "fiscal_period_id": fixture["fiscal_period_id"],
                "entry_date": "2026-11-15",
            }
            draft_created = await client.post(
                draft_url,
                json=draft_payload,
                headers={
                    **auth("journal_creator"),
                    "Idempotency-Key": "full-http-journal-draft-v1",
                },
            )
            assert draft_created.status_code == 201, draft_created.text
            draft = draft_created.json()
            assert draft["invoice_id"] == invoice_id
            assert draft["coding_id"] == coding_id
            assert draft["journal_entry"]["status"] == "DRAFT"
            journal_entry_id = draft["journal_entry_id"]

            draft_read = await client.get(draft_url, headers=auth("coding_reviewer"))
            assert draft_read.status_code == 200, draft_read.text
            assert draft_read.json()["journal_entry_id"] == journal_entry_id

            posted_response = await client.post(
                f"/api/v1/accounting/journal-entries/{journal_entry_id}/post",
                headers=auth("poster"),
            )
            assert posted_response.status_code == 200, posted_response.text
            assert posted_response.json()["status"] == "POSTED"
            assert posted_response.json()["posted_by"] == users["poster"]

            posting_retry = await client.post(
                f"/api/v1/accounting/journal-entries/{journal_entry_id}/post",
                headers=auth("poster"),
            )
            assert posting_retry.status_code == 200, posting_retry.text
            assert posting_retry.json()["status"] == "POSTED"
            assert posting_retry.json()["posted_by"] == users["poster"]

            journal_read = await client.get(
                f"/api/v1/accounting/journal-entries/{journal_entry_id}",
                headers=auth("coding_reviewer"),
            )
            assert journal_read.status_code == 200, journal_read.text
            assert journal_read.json()["status"] == "POSTED"

        source_link = await session.scalar(
            select(SupplierInvoiceJournalDraft).where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.invoice_id == invoice_id,
            )
        )
        assert source_link is not None
        assert source_link.coding_id == coding_id
        assert source_link.journal_entry_id == journal_entry_id

        postings = list(
            await session.scalars(
                select(LedgerPosting)
                .where(
                    LedgerPosting.organization_id == organization_id,
                    LedgerPosting.journal_entry_id == journal_entry_id,
                )
                .order_by(LedgerPosting.line_number)
            )
        )
        assert len(postings) == 3
        assert [row.account_id for row in postings] == [
            fixture["accounts"]["debit"],
            fixture["accounts"]["tax"],
            fixture["accounts"]["payable"],
        ]
        assert sum((Decimal(row.debit) for row in postings), Decimal("0.00")) == Decimal("118.00")
        assert sum((Decimal(row.credit) for row in postings), Decimal("0.00")) == Decimal("118.00")

        persisted_entry = await session.get(JournalEntry, journal_entry_id)
        assert persisted_entry is not None
        assert persisted_entry.status.value == "POSTED"
        assert persisted_entry.posted_by == users["poster"]

        audit_rows = list(
            await session.scalars(
                select(AuditLog)
                .where(AuditLog.organization_id == organization_id)
                .order_by(AuditLog.sequence_no)
            )
        )
        assert [row.action for row in audit_rows] == [
            "SUPPLIER_INVOICE_CREATED",
            "SUPPLIER_INVOICE_APPROVED",
            "SUPPLIER_INVOICE_ACCOUNTING_CODING_CREATED",
            "SUPPLIER_INVOICE_ACCOUNTING_CODING_APPROVED",
            "JOURNAL_ENTRY_CREATED",
            "SUPPLIER_INVOICE_JOURNAL_DRAFT_CREATED",
            "JOURNAL_ENTRY_POSTED",
        ]
        assert all(
            current.previous_hash == previous.record_hash
            for previous, current in zip(audit_rows, audit_rows[1:])
        )
        assert await session.scalar(
            select(func.count(LedgerPosting.id)).where(
                LedgerPosting.organization_id == organization_id,
                LedgerPosting.journal_entry_id == journal_entry_id,
            )
        ) == 3
    finally:
        application.dependency_overrides.clear()
        await session.close()
        await transaction.rollback()
        await connection.close()
        await engine.dispose()
