import asyncio
import os
import uuid
from contextlib import asynccontextmanager

import asyncpg
import pytest


async def _connection(*, cleanup: bool = False) -> asyncpg.Connection:
    if cleanup:
        user = os.getenv("POSTGRES_CLEANUP_USER") or os.getenv(
            "POSTGRES_MIGRATION_USER", "fip_migrator"
        )
        password = os.getenv("POSTGRES_CLEANUP_PASSWORD") or os.getenv(
            "POSTGRES_MIGRATION_PASSWORD", "fip_migration_password"
        )
    else:
        user = os.getenv("POSTGRES_USER", "fip_user")
        password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    return await asyncpg.connect(
        host=os.getenv("POSTGRES_SERVER", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=user,
        password=password,
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )


def _require_cleanup_identity() -> None:
    if not os.getenv("POSTGRES_CLEANUP_USER") or not os.getenv("POSTGRES_CLEANUP_PASSWORD"):
        pytest.skip("Committed concurrency fixtures require a separate privileged cleanup identity")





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


async def _insert_coding_fixture(conn: asyncpg.Connection) -> dict[str, str]:
    organization_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO organizations (
            id, name, is_active, functional_currency_code, created_at, updated_at
        )
        VALUES ($1, $2, true, 'XAF', now(), now())
        """,
        organization_id,
        f"ap-coding-test-{organization_id}",
    )
    invoice_creator = await _insert_user(conn, organization_id, "ACCOUNTANT", "invoice-creator")
    invoice_approver = await _insert_user(conn, organization_id, "MANAGER", "invoice-approver")
    coding_creator = await _insert_user(conn, organization_id, "ACCOUNTANT", "coding-creator")
    coding_reviewer = await _insert_user(conn, organization_id, "MANAGER", "coding-reviewer")

    supplier_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO suppliers (
            id, organization_id, code, legal_name, is_active,
            created_by, updated_by, created_at, updated_at
        )
        VALUES ($1, $2, $3, 'Test-only supplier fixture', true, $4, $4, now(), now())
        """,
        supplier_id,
        organization_id,
        f"SUP-{supplier_id[:8].upper()}",
        invoice_creator,
    )

    invoice_id = str(uuid.uuid4())
    await conn.execute(
        """
        INSERT INTO supplier_invoices (
            id, organization_id, supplier_id, invoice_number, invoice_date, due_date,
            currency_code, subtotal, tax_amount, total_amount, description, status,
            created_by, updated_by, approved_by, approved_at, created_at, updated_at
        )
        VALUES (
            $1, $2, $3, $4, DATE '2026-11-01', DATE '2026-11-30',
            'XAF', 100.00, 18.00, 118.00, 'test-only invoice fixture', 'DRAFT',
            $5, $5, NULL, NULL, now(), now()
        )
        """,
        invoice_id,
        organization_id,
        supplier_id,
        f"INV-{invoice_id[:8]}",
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

    payable_account_id = str(uuid.uuid4())
    debit_account_id = str(uuid.uuid4())
    tax_account_id = str(uuid.uuid4())
    for account_id, code, account_type in (
        (payable_account_id, "AP-TEST", "PAYABLE_BUCKET"),
        (debit_account_id, "EXP-TEST", "OPERATING_BUCKET"),
        (tax_account_id, "TAX-TEST", "TAX_BUCKET"),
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
        VALUES (
            $1, now(), now(), $2, $3, 1, 'XAF', 100.00, 18.00, 118.00,
            $4, $5, 'DRAFT', $6, repeat('a', 64), $7
        )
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
    return {
        "organization_id": organization_id,
        "invoice_id": invoice_id,
        "supplier_id": supplier_id,
        "coding_id": coding_id,
        "invoice_creator": invoice_creator,
        "invoice_approver": invoice_approver,
        "coding_creator": coding_creator,
        "coding_reviewer": coding_reviewer,
        "payable_account_id": payable_account_id,
        "debit_account_id": debit_account_id,
        "tax_account_id": tax_account_id,
    }


@pytest.mark.asyncio
async def test_supplier_invoice_accounting_coding_schema_and_guards_are_deployed() -> None:
    conn = await _connection()
    try:
        header = await conn.fetchrow(
            """
            SELECT c.oid
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema()
              AND c.relname = 'supplier_invoice_accounting_codings'
              AND c.relkind IN ('r', 'p')
            """
        )
        lines = await conn.fetchrow(
            """
            SELECT c.oid
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema()
              AND c.relname = 'supplier_invoice_accounting_coding_lines'
              AND c.relkind IN ('r', 'p')
            """
        )
        assert header is not None
        assert lines is not None

        header_constraints = {
            row["conname"]: row["contype"]
            for row in await conn.fetch(
                "SELECT conname, contype::text AS contype FROM pg_constraint WHERE conrelid = $1",
                header["oid"],
            )
        }
        assert header_constraints["uq_supplier_invoice_accounting_codings_invoice_version"] == "u"
        assert header_constraints["uq_supplier_invoice_accounting_codings_idempotency"] == "u"
        assert header_constraints["fk_supplier_invoice_accounting_codings_org_invoice"] == "f"
        assert header_constraints["fk_supplier_invoice_accounting_codings_org_payable_account"] == "f"

        index = await conn.fetchrow(
            """
            SELECT indexdef
            FROM pg_indexes
            WHERE schemaname = current_schema()
              AND indexname = 'uq_supplier_invoice_accounting_codings_active'
            """
        )
        assert index is not None
        index_definition = index["indexdef"].lower()
        assert "where" in index_definition
        assert "status" in index_definition
        assert "draft" in index_definition
        assert "approved" in index_definition

        trigger_rows = await conn.fetch(
            """
            SELECT t.tgname, pg_get_triggerdef(t.oid) AS trigger_definition
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema()
              AND c.relname IN (
                  'supplier_invoice_accounting_codings',
                  'supplier_invoice_accounting_coding_lines'
              )
              AND NOT t.tgisinternal
            """
        )
        trigger_names = {row["tgname"] for row in trigger_rows}
        assert {
            "trg_ap_coding_header_guard",
            "trg_ap_coding_line_guard",
            "trg_ap_coding_header_balance",
            "trg_ap_coding_line_balance",
        }.issubset(trigger_names)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_supplier_invoice_accounting_coding_is_tenant_scoped_and_immutable_after_approval() -> None:
    conn = await _connection()
    try:
        async with _isolated(conn):
            fixture = await _insert_coding_fixture(conn)
            await conn.execute(
                """
                UPDATE supplier_invoice_accounting_codings
                   SET status = 'APPROVED', decided_by = $1, decided_at = now()
                 WHERE organization_id = $2 AND id = $3
                """,
                fixture["coding_reviewer"],
                fixture["organization_id"],
                fixture["coding_id"],
            )

            with pytest.raises(asyncpg.PostgresError, match="Only a DRAFT coding"):
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE supplier_invoice_accounting_codings
                           SET payable_account_id = $1
                         WHERE organization_id = $2 AND id = $3
                        """,
                        fixture["debit_account_id"],
                        fixture["organization_id"],
                        fixture["coding_id"],
                    )

            with pytest.raises(asyncpg.PostgresError, match="DRAFT"):
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE supplier_invoice_accounting_coding_lines
                           SET amount = 99.00
                         WHERE organization_id = $1 AND coding_id = $2
                        """,
                        fixture["organization_id"],
                        fixture["coding_id"],
                    )

            with pytest.raises(asyncpg.PostgresError):
                async with conn.transaction():
                    await conn.execute(
                        """
                        INSERT INTO supplier_invoice_accounting_coding_lines (
                            id, created_at, updated_at, organization_id, coding_id,
                            line_number, account_id, amount, description
                        )
                        VALUES ($1, now(), now(), $2, $3, 2, $4, 1.00, 'late line')
                        """,
                        str(uuid.uuid4()),
                        fixture["organization_id"],
                        fixture["coding_id"],
                        fixture["debit_account_id"],
                    )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_supplier_invoice_accounting_coding_rejects_incomplete_subtotal_allocation() -> None:
    conn = await _connection()
    try:
        async with _isolated(conn):
            fixture = await _insert_coding_fixture(conn)
            with pytest.raises(asyncpg.PostgresError, match="must equal the invoice subtotal"):
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE supplier_invoice_accounting_coding_lines
                           SET amount = 99.00
                         WHERE organization_id = $1 AND coding_id = $2
                        """,
                        fixture["organization_id"],
                        fixture["coding_id"],
                    )
    finally:
        await conn.close()



@pytest.mark.asyncio
async def test_active_supplier_invoice_coding_blocks_invoice_cancellation() -> None:
    conn = await _connection()
    try:
        async with _isolated(conn):
            fixture = await _insert_coding_fixture(conn)
            with pytest.raises(asyncpg.PostgresError, match="active accounting coding cannot be cancelled"):
                async with conn.transaction():
                    await conn.execute(
                        """
                        UPDATE supplier_invoices
                           SET status = 'CANCELLED', approved_at = NULL
                         WHERE organization_id = $1 AND id = $2
                        """,
                        fixture["organization_id"],
                        fixture["invoice_id"],
                    )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_active_supplier_invoice_coding_is_unique_per_invoice() -> None:
    conn = await _connection()
    try:
        async with _isolated(conn):
            fixture = await _insert_coding_fixture(conn)
            with pytest.raises(asyncpg.PostgresError):
                async with conn.transaction():
                    await conn.execute(
                        """
                        INSERT INTO supplier_invoice_accounting_codings (
                            id, created_at, updated_at, organization_id, invoice_id, version,
                            currency_code_snapshot, subtotal_snapshot, tax_amount_snapshot,
                            total_amount_snapshot, payable_account_id, tax_component_account_id,
                            status, idempotency_key, request_hash, created_by
                        )
                        VALUES (
                            $1, now(), now(), $2, $3, 2, 'XAF', 100.00, 18.00, 118.00,
                            $4, $5, 'DRAFT', $6, repeat('b', 64), $7
                        )
                        """,
                        str(uuid.uuid4()),
                        fixture["organization_id"],
                        fixture["invoice_id"],
                        fixture["payable_account_id"],
                        fixture["tax_account_id"],
                        f"second-coding-{uuid.uuid4()}",
                        fixture["coding_creator"],
                    )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_supplier_invoice_coding_rejects_cross_tenant_debit_account() -> None:
    conn = await _connection()
    try:
        async with _isolated(conn):
            fixture = await _insert_coding_fixture(conn)
            foreign_organization_id = str(uuid.uuid4())
            await conn.execute(
                """
                INSERT INTO organizations (
                    id, name, is_active, functional_currency_code, created_at, updated_at
                )
                VALUES ($1, $2, true, 'XAF', now(), now())
                """,
                foreign_organization_id,
                f"foreign-ap-coding-test-{foreign_organization_id}",
            )
            foreign_account_id = str(uuid.uuid4())
            await conn.execute(
                """
                INSERT INTO accounts (
                    id, organization_id, code, name, is_active, account_type,
                    level, path, created_at, updated_at
                )
                VALUES ($1, $2, 'FOREIGN-EXP', 'Foreign expense', true, 'FOREIGN_BUCKET', 1, '/', now(), now())
                """,
                foreign_account_id,
                foreign_organization_id,
            )
            with pytest.raises(asyncpg.PostgresError, match="active and belong to this organization"):
                async with conn.transaction():
                    await conn.execute(
                        """
                        INSERT INTO supplier_invoice_accounting_coding_lines (
                            id, created_at, updated_at, organization_id, coding_id,
                            line_number, account_id, amount, description
                        )
                        VALUES ($1, now(), now(), $2, $3, 2, $4, 1.00, 'cross-tenant attempt')
                        """,
                        str(uuid.uuid4()),
                        fixture["organization_id"],
                        fixture["coding_id"],
                        foreign_account_id,
                    )
    finally:
        await conn.close()

async def _wait_for_lock_wait(observer: asyncpg.Connection, waiting_pid: int) -> bool:
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        row = await observer.fetchrow(
            """
            SELECT wait_event_type, pg_blocking_pids(pid) AS blocking_pids
              FROM pg_stat_activity
             WHERE pid = $1
            """,
            waiting_pid,
        )
        if row is not None and row["wait_event_type"] == "Lock" and row["blocking_pids"]:
            return True
        await asyncio.sleep(0.05)
    return False


async def _cleanup_coding_fixture(conn: asyncpg.Connection, fixture: dict[str, str]) -> None:
    """Remove committed concurrency fixtures from the disposable integration database."""
    transaction = conn.transaction()
    await transaction.start()
    try:
        # Use the isolated test-only cleanup identity; the runtime role cannot
        # disable triggers or remove append-only evidence.
        await conn.execute("SET LOCAL session_replication_role = 'replica'")
        organization_id = fixture["organization_id"]
        await conn.execute(
            "DELETE FROM supplier_invoice_accounting_coding_lines WHERE organization_id = $1",
            organization_id,
        )
        await conn.execute(
            "DELETE FROM supplier_invoice_accounting_codings WHERE organization_id = $1",
            organization_id,
        )
        await conn.execute("DELETE FROM supplier_invoices WHERE organization_id = $1", organization_id)
        await conn.execute("DELETE FROM suppliers WHERE organization_id = $1", organization_id)
        await conn.execute("DELETE FROM accounts WHERE organization_id = $1", organization_id)
        await conn.execute(
            "DELETE FROM organization_memberships WHERE organization_id = $1",
            organization_id,
        )
        await conn.execute(
            "DELETE FROM users WHERE id = ANY($1::text[])",
            [
                fixture["invoice_creator"],
                fixture["invoice_approver"],
                fixture["coding_creator"],
                fixture["coding_reviewer"],
            ],
        )
        await conn.execute("DELETE FROM organizations WHERE id = $1", organization_id)
        await transaction.commit()
    except BaseException:
        await transaction.rollback()
        raise


@pytest.mark.parametrize(
    ("target_name", "table_name", "fixture_key"),
    [
        ("supplier", "suppliers", "supplier_id"),
        ("payable account", "accounts", "payable_account_id"),
        ("tax-component account", "accounts", "tax_account_id"),
        ("debit-allocation account", "accounts", "debit_account_id"),
    ],
)
@pytest.mark.asyncio
async def test_coding_decision_serializes_with_supplier_and_account_deactivation(
    target_name: str,
    table_name: str,
    fixture_key: str,
) -> None:
    _require_cleanup_identity()
    setup = await _connection()
    try:
        fixture_transaction = setup.transaction()
        await fixture_transaction.start()
        fixture = await _insert_coding_fixture(setup)
        await fixture_transaction.commit()
    finally:
        await setup.close()

    locker = await _connection()
    decider = await _connection()
    observer = await _connection()
    lock_transaction = locker.transaction()
    decision_transaction = decider.transaction()
    decision_task: asyncio.Task | None = None
    lock_started = False
    decision_started = False
    try:
        await lock_transaction.start()
        lock_started = True
        target_id = fixture[fixture_key]
        locked = await locker.fetchrow(
            f"SELECT id FROM {table_name} WHERE organization_id = $1 AND id = $2 FOR UPDATE",
            fixture["organization_id"],
            target_id,
        )
        assert locked is not None
        await locker.execute(
            f"UPDATE {table_name} SET is_active = FALSE WHERE organization_id = $1 AND id = $2",
            fixture["organization_id"],
            target_id,
        )

        await decision_transaction.start()
        decision_started = True
        waiting_pid = await decider.fetchval("SELECT pg_backend_pid()")
        decision_task = asyncio.create_task(
            decider.execute(
                """
                UPDATE supplier_invoice_accounting_codings
                   SET status = 'APPROVED', decided_by = $1, decided_at = now()
                 WHERE organization_id = $2 AND id = $3
                """,
                fixture["coding_reviewer"],
                fixture["organization_id"],
                fixture["coding_id"],
            )
        )

        blocked = await _wait_for_lock_wait(observer, waiting_pid)
        if not blocked:
            await lock_transaction.rollback()
            lock_started = False
            try:
                await decision_task
            except asyncpg.PostgresError:
                pass
            await decision_transaction.rollback()
            decision_started = False
            pytest.fail(
                f"Coding approval did not wait for concurrent {target_name} deactivation"
            )

        # Once the deactivation commits, the waiting database guard must observe
        # the inactive row and reject the approval rather than approve stale evidence.
        await lock_transaction.commit()
        lock_started = False
        with pytest.raises(asyncpg.PostgresError) as decision_error:
            await decision_task
        assert decision_error.value.sqlstate == "23514"
        assert "active" in str(decision_error.value).lower()
        await decision_transaction.rollback()
        decision_started = False

        persisted_status = await observer.fetchval(
            """
            SELECT status
              FROM supplier_invoice_accounting_codings
             WHERE organization_id = $1 AND id = $2
            """,
            fixture["organization_id"],
            fixture["coding_id"],
        )
        assert persisted_status == "DRAFT"
        persisted_active = await observer.fetchval(
            f"SELECT is_active FROM {table_name} WHERE organization_id = $1 AND id = $2",
            fixture["organization_id"],
            target_id,
        )
        assert persisted_active is False
    finally:
        if decision_task is not None and not decision_task.done():
            decision_task.cancel()
            try:
                await decision_task
            except BaseException:
                pass
        if decision_started:
            await decision_transaction.rollback()
        if lock_started:
            await lock_transaction.rollback()
        await locker.close()
        await decider.close()
        await observer.close()
        cleanup = await _connection(cleanup=True)
        try:
            await _cleanup_coding_fixture(cleanup, fixture)
        finally:
            await cleanup.close()

