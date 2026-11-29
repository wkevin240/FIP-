import asyncio
import os
from datetime import date
from decimal import Decimal
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.schemas.supplier_payment import SupplierPaymentCreate
from app.models.supplier_payment import SupplierPaymentMethod
from app.services.supplier_payment_service import SupplierPaymentService


async def _connection(admin: bool = False) -> asyncpg.Connection:
    if admin:
        return await asyncpg.connect(
            host=os.getenv("POSTGRES_SERVER", "localhost"),
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            user=os.getenv("POSTGRES_MIGRATION_USER", os.getenv("POSTGRES_USER", "fip_user")),
            password=os.getenv("POSTGRES_MIGRATION_PASSWORD", os.getenv("POSTGRES_PASSWORD", "fip_password")),
            database=os.getenv("POSTGRES_DB", "fip_db"),
        )
    return await asyncpg.connect(
        host=os.getenv("POSTGRES_SERVER", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "fip_user"),
        password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )


async def _expect_rejected(conn, query, *args, sqlstate=None):
    savepoint = conn.transaction()
    await savepoint.start()
    try:
        await conn.execute(query, *args)
    except asyncpg.PostgresError as exc:
        await savepoint.rollback()
        if sqlstate is not None:
            assert exc.sqlstate == sqlstate
        return
    await savepoint.rollback()
    raise AssertionError("Expected PostgreSQL to reject the mutation")


@pytest.mark.asyncio
async def test_supplier_payment_tables_constraints_and_triggers_are_deployed():
    conn = await _connection()
    try:
        expected_tables = {"supplier_payments", "supplier_payment_allocations", "supplier_payment_reversals"}
        rows = await conn.fetch(
            "SELECT tablename FROM pg_tables WHERE schemaname=current_schema() AND tablename=ANY($1::text[])",
            list(expected_tables),
        )
        assert {row["tablename"] for row in rows} == expected_tables
        expected_constraints = {
            "uq_supplier_payment_organization_id_id",
            "uq_supplier_payment_org_supplier_reference",
            "uq_supplier_payment_org_idempotency",
            "ck_supplier_payment_amount_positive",
            "ck_supplier_payment_method",
            "ck_supplier_payment_currency_code_canonical",
            "uq_supplier_payment_allocation_pair",
            "uq_supplier_payment_allocation_org_idempotency",
            "fk_supplier_payment_allocation_invoice_same_organization",
            "fk_supplier_payment_allocation_payment_same_organization",
            "uq_supplier_payment_reversal_payment",
        }
        rows = await conn.fetch(
            "SELECT conname, convalidated FROM pg_constraint WHERE conname=ANY($1::text[])",
            list(expected_constraints),
        )
        assert {row["conname"] for row in rows if row["convalidated"]} == expected_constraints
        rows = await conn.fetch(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname=ANY($1::text[])",
            [
                "trg_supplier_payment_active_supplier",
                "trg_supplier_payment_allocation_invariants",
                "trg_supplier_payment_reversal_separation",
                "trg_supplier_payments_append_only",
                "trg_supplier_payment_allocations_append_only",
                "trg_supplier_payment_reversals_append_only",
                "trg_supplier_invoice_payment_invariants",
            ],
        )
        assert len(rows) == 7
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_supplier_payment_postgres_guards_overallocation_reversal_and_invoice_cancellation():
    conn = await _connection(admin=True)
    transaction = conn.transaction()
    await transaction.start()
    suffix = uuid4().hex
    org_id = f"payment-org-{suffix}"
    creator_id = f"payment-creator-{suffix}"
    manager_id = f"payment-manager-{suffix}"
    supplier_id = f"payment-supplier-{suffix}"
    invoice_one = f"payment-invoice-one-{suffix}"
    invoice_two = f"payment-invoice-two-{suffix}"
    payment_one = f"payment-one-{suffix}"
    payment_two = f"payment-two-{suffix}"
    allocation_one = f"allocation-one-{suffix}"
    reversal_one = f"reversal-one-{suffix}"
    try:
        await conn.execute(
            "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
            org_id, f"Payment integration {suffix}",
        )
        await conn.execute(
            """
            INSERT INTO users (id, email, hashed_password, is_active, is_superuser)
            VALUES ($1, $2, 'not-a-real-password-hash', TRUE, FALSE),
                   ($3, $4, 'not-a-real-password-hash', TRUE, FALSE)
            """,
            creator_id, f"creator-{suffix}@example.test",
            manager_id, f"manager-{suffix}@example.test",
        )
        await conn.execute(
            """
            INSERT INTO suppliers (id, organization_id, code, legal_name, is_active, created_by, updated_by)
            VALUES ($1, $2, $3, 'Integration supplier', TRUE, $4, $4)
            """,
            supplier_id, org_id, f"S{suffix[:12].upper()}", creator_id,
        )
        for invoice_id, number, amount in (
            (invoice_one, f"INV-A-{suffix}", "80.00"),
            (invoice_two, f"INV-B-{suffix}", "60.00"),
        ):
            await conn.execute(
                """
                INSERT INTO supplier_invoices (
                    id, organization_id, supplier_id, invoice_number,
                    invoice_date, due_date, currency_code, subtotal, tax_amount,
                    total_amount, status, created_by, updated_by, approved_by, approved_at
                ) VALUES (
                    $1, $2, $3, $4, DATE '2026-11-01', DATE '2026-11-30',
                    'XAF', $5, 0, $5, 'APPROVED', $6, $6, $7, now()
                )
                """,
                invoice_id, org_id, supplier_id, number, amount, creator_id, manager_id,
            )
        await conn.execute(
            """
            INSERT INTO supplier_payments (
                id, organization_id, supplier_id, payment_reference, payment_date,
                currency_code, amount, payment_method, idempotency_key, created_by
            ) VALUES ($1, $2, $3, 'BANK-REF-1', DATE '2026-11-20',
                      'XAF', 100, 'BANK_TRANSFER', $4, $5)
            """,
            payment_one, org_id, supplier_id, f"key-{suffix}", creator_id,
        )
        await conn.execute(
            """
            INSERT INTO supplier_payment_allocations (
                id, organization_id, payment_id, invoice_id, supplier_id,
                amount, idempotency_key, created_by
            ) VALUES ($1, $2, $3, $4, $5, 70, $6, $7)
            """,
            allocation_one, org_id, payment_one, invoice_one, supplier_id,
            f"allocation-key-{suffix}", creator_id,
        )
        await _expect_rejected(
            conn,
            """
            INSERT INTO supplier_payment_allocations (
                id, organization_id, payment_id, invoice_id, supplier_id,
                amount, idempotency_key, created_by
            ) VALUES ($1, $2, $3, $4, $5, 20, $6, $7)
            """,
            f"over-invoice-{suffix}", org_id, payment_one, invoice_one,
            supplier_id, f"over-invoice-key-{suffix}", creator_id, sqlstate="23514",
        )
        await _expect_rejected(
            conn,
            """
            INSERT INTO supplier_payment_allocations (
                id, organization_id, payment_id, invoice_id, supplier_id,
                amount, idempotency_key, created_by
            ) VALUES ($1, $2, $3, $4, $5, 40, $6, $7)
            """,
            f"over-payment-{suffix}", org_id, payment_one, invoice_two,
            supplier_id, f"over-payment-key-{suffix}", creator_id, sqlstate="23514",
        )
        await _expect_rejected(
            conn,
            """
            UPDATE supplier_invoices SET status='CANCELLED', approved_by=NULL, approved_at=NULL
            WHERE organization_id=$1 AND id=$2
            """,
            org_id, invoice_one, sqlstate="23514",
        )
        await _expect_rejected(
            conn,
            """
            INSERT INTO supplier_payment_reversals (
                id, organization_id, payment_id, reason, reversed_by, reversed_at
            ) VALUES ($1, $2, $3, 'same actor', $4, now())
            """,
            f"self-reversal-{suffix}", org_id, payment_one, creator_id, sqlstate="42501",
        )
        await conn.execute(
            """
            INSERT INTO supplier_payment_reversals (
                id, organization_id, payment_id, reason, reversed_by, reversed_at
            ) VALUES ($1, $2, $3, 'duplicate payment instruction', $4, now())
            """,
            reversal_one, org_id, payment_one, manager_id,
        )
        active = await conn.fetchval(
            """
            SELECT COALESCE(SUM(a.amount), 0)
            FROM supplier_payment_allocations a
            LEFT JOIN supplier_payment_reversals r
              ON r.organization_id=a.organization_id AND r.payment_id=a.payment_id
            WHERE a.organization_id=$1 AND a.invoice_id=$2 AND r.id IS NULL
            """,
            org_id, invoice_one,
        )
        assert active == 0
        await conn.execute(
            """
            UPDATE supplier_invoices SET status='CANCELLED', approved_by=NULL, approved_at=NULL
            WHERE organization_id=$1 AND id=$2
            """,
            org_id, invoice_one,
        )
        await conn.execute(
            """
            INSERT INTO supplier_payments (
                id, organization_id, supplier_id, payment_reference, payment_date,
                currency_code, amount, payment_method, idempotency_key, created_by
            ) VALUES ($1, $2, $3, 'BANK-REF-2', DATE '2026-11-20',
                      'XAF', 60, 'BANK_TRANSFER', $4, $5)
            """,
            payment_two, org_id, supplier_id, f"key-two-{suffix}", creator_id,
        )
        await conn.execute(
            """
            INSERT INTO supplier_payment_allocations (
                id, organization_id, payment_id, invoice_id, supplier_id,
                amount, idempotency_key, created_by
            ) VALUES ($1, $2, $3, $4, $5, 60, $6, $7)
            """,
            f"allocation-two-{suffix}", org_id, payment_two, invoice_two,
            supplier_id, f"allocation-two-key-{suffix}", creator_id,
        )
        await _expect_rejected(
            conn,
            "UPDATE supplier_payments SET amount=99 WHERE organization_id=$1 AND id=$2",
            org_id, payment_one, sqlstate="55000",
        )
        await _expect_rejected(
            conn,
            "UPDATE supplier_payment_allocations SET amount=1 WHERE organization_id=$1 AND id=$2",
            org_id, allocation_one, sqlstate="55000",
        )
        await _expect_rejected(
            conn,
            "UPDATE supplier_payment_reversals SET reason='rewritten' WHERE organization_id=$1 AND id=$2",
            org_id, reversal_one, sqlstate="55000",
        )
        await _expect_rejected(
            conn,
            """
            UPDATE supplier_invoices SET status='CANCELLED', approved_by=NULL, approved_at=NULL
            WHERE organization_id=$1 AND id=$2
            """,
            org_id, invoice_two, sqlstate="23514",
        )
    finally:
        await transaction.rollback()
        await conn.close()



@pytest.mark.asyncio
async def test_concurrent_same_key_supplier_payment_returns_one_persisted_payment():
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    database_uri = (
        f"postgresql+asyncpg://{os.getenv('POSTGRES_USER', 'fip_user')}"
        f":{os.getenv('POSTGRES_PASSWORD', 'fip_password')}@{server}"
        f":{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'fip_db')}"
    )
    engine = create_async_engine(database_uri, pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    suffix = uuid4().hex
    organization_id = f"payment-idempotency-org-{suffix}"
    actor_id = f"payment-idempotency-actor-{suffix}"
    supplier_id = f"payment-idempotency-supplier-{suffix}"
    idempotency_key = f"payment-idempotency-{suffix}"
    payment_reference = f"PAY-{suffix[:20].upper()}"
    blocker = await _connection(admin=True)
    tasks = []
    barrier = asyncio.Event()
    arrivals = 0

    try:
        await blocker.execute(
            "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
            organization_id,
            f"Payment idempotency {suffix}",
        )
        await blocker.execute(
            """
            INSERT INTO users (id, email, hashed_password, is_active, is_superuser)
            VALUES ($1, $2, 'integration-only', TRUE, FALSE)
            """,
            actor_id,
            f"payment-idempotency-{suffix}@example.test",
        )
        await blocker.execute(
            """
            INSERT INTO suppliers (
                id, organization_id, code, legal_name, is_active, created_by, updated_by
            ) VALUES ($1, $2, $3, 'Idempotency integration supplier', TRUE, $4, $4)
            """,
            supplier_id,
            organization_id,
            f"P{suffix[:12].upper()}",
            actor_id,
        )

        payment_data = SupplierPaymentCreate(
            supplier_id=supplier_id,
            payment_reference=payment_reference,
            payment_date=date(2026, 11, 29),
            currency_code="XAF",
            amount=Decimal("125.50"),
            payment_method=SupplierPaymentMethod.BANK_TRANSFER,
        )

        async def record_payment():
            nonlocal arrivals
            async with sessions() as session:
                pid_result = await session.execute(text("SELECT pg_backend_pid()"))
                backend_pid = pid_result.scalar_one()
                original_scalar = session.scalar
                scalar_calls = 0

                class FirstLookupBarrier:
                    def __init__(self, wrapped):
                        self._wrapped = wrapped

                    async def scalar(self, statement, *args, **kwargs):
                        nonlocal arrivals, scalar_calls
                        result = await original_scalar(statement, *args, **kwargs)
                        scalar_calls += 1
                        if scalar_calls == 1:
                            arrivals += 1
                            if arrivals == 2:
                                barrier.set()
                            await asyncio.wait_for(barrier.wait(), timeout=5)
                        return result

                    def __getattr__(self, name):
                        return getattr(self._wrapped, name)

                service = SupplierPaymentService(FirstLookupBarrier(session))
                response = await service.record_payment(
                    organization_id, actor_id, payment_data, idempotency_key
                )
                return response, backend_pid

        tasks = [
            asyncio.create_task(record_payment()),
            asyncio.create_task(record_payment()),
        ]
        first_result, second_result = await asyncio.gather(*tasks)
        first, first_pid = first_result
        second, second_pid = second_result

        assert first_pid != second_pid
        assert first["id"] == second["id"]
        assert first["status"] == second["status"] == "UNAPPLIED"
        assert await blocker.fetchval(
            "SELECT count(*) FROM supplier_payments WHERE organization_id = $1",
            organization_id,
        ) == 1
        assert await blocker.fetchval(
            """
            SELECT count(*) FROM audit_logs
            WHERE organization_id = $1 AND action = 'SUPPLIER_PAYMENT_RECORDED'
            """,
            organization_id,
        ) == 1
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await engine.dispose()
        try:
            await blocker.execute("SET session_replication_role = replica")
            await blocker.execute(
                "DELETE FROM audit_logs WHERE organization_id = $1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM supplier_payments WHERE organization_id = $1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM suppliers WHERE organization_id = $1",
                organization_id,
            )
            await blocker.execute("DELETE FROM users WHERE id = $1", actor_id)
            await blocker.execute(
                "DELETE FROM organizations WHERE id = $1",
                organization_id,
            )
        finally:
            await blocker.execute("SET session_replication_role = origin")
            await blocker.close()
