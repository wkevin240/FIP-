import asyncio
import hashlib
import os
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from fastapi import HTTPException

from app.schemas.supplier_payment import (
    SupplierPaymentAllocationCreate,
    SupplierPaymentCreate,
    SupplierPaymentReverse,
    SupplierPaymentWorklistStatus,
)
from app.models.supplier_payment import SupplierPaymentMethod
from app.services.supplier_payment_service import SupplierPaymentService


async def _connection(admin: bool = False) -> asyncpg.Connection:
    if admin:
        return await asyncpg.connect(
            host=os.getenv("POSTGRES_SERVER", "localhost"),
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            user=os.getenv(
                "POSTGRES_CLEANUP_USER",
                os.getenv("POSTGRES_MIGRATION_USER", os.getenv("POSTGRES_USER", "fip_user")),
            ),
            password=os.getenv(
                "POSTGRES_CLEANUP_PASSWORD",
                os.getenv("POSTGRES_MIGRATION_PASSWORD", os.getenv("POSTGRES_PASSWORD", "fip_password")),
            ),
            database=os.getenv("POSTGRES_DB", "fip_db"),
        )
    return await asyncpg.connect(
        host=os.getenv("POSTGRES_SERVER", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "fip_user"),
        password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )


def _require_cleanup_identity() -> None:
    if not os.getenv("POSTGRES_CLEANUP_USER") or not os.getenv("POSTGRES_CLEANUP_PASSWORD"):
        pytest.skip("Committed concurrency fixtures require a separate privileged cleanup identity")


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
            "ck_supplier_payment_identity_snapshot_pair",
            "uq_supplier_payment_allocation_pair",
            "uq_supplier_payment_allocation_org_idempotency",
            "fk_supplier_payment_allocation_invoice_same_organization",
            "fk_supplier_payment_allocation_payment_same_organization",
            "uq_supplier_payment_reversal_payment",
            "uq_supplier_payment_reversal_org_idempotency",
            "ck_supplier_payment_reversal_idempotency_not_blank",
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
                "trg_supplier_payment_identity_snapshot",
                "trg_supplier_payment_allocation_invariants",
                "trg_supplier_payment_reversal_separation",
                "trg_supplier_payment_reversal_idempotency_required",
                "trg_supplier_payments_append_only",
                "trg_supplier_payment_allocations_append_only",
                "trg_supplier_payment_reversals_append_only",
                "trg_supplier_invoice_payment_invariants",
            ],
        )
        assert len(rows) == 9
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
                id, organization_id, payment_id, idempotency_key, reason, reversed_by, reversed_at
            ) VALUES ($1, $2, $3, NULL, 'missing idempotency key', $4, now())
            """,
            f"missing-reversal-key-{suffix}", org_id, payment_one, manager_id, sqlstate="23514",
        )
        await _expect_rejected(
            conn,
            """
            INSERT INTO supplier_payment_reversals (
                id, organization_id, payment_id, idempotency_key, reason, reversed_by, reversed_at
            ) VALUES ($1, $2, $3, $4, 'same actor', $5, now())
            """,
            f"self-reversal-{suffix}", org_id, payment_one, f"self-reversal-key-{suffix}", creator_id, sqlstate="42501",
        )
        await conn.execute(
            """
            INSERT INTO supplier_payment_reversals (
                id, organization_id, payment_id, idempotency_key, reason, reversed_by, reversed_at
            ) VALUES ($1, $2, $3, $4, 'duplicate payment instruction', $5, now())
            """,
            reversal_one, org_id, payment_one, f"reversal-key-{suffix}", manager_id,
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
        await _expect_rejected(
            conn,
            """
            INSERT INTO supplier_payment_reversals (
                id, organization_id, payment_id, idempotency_key, reason, reversed_by, reversed_at
            ) VALUES ($1, $2, $3, $4, 'duplicate key on another payment', $5, now())
            """,
            f"duplicate-reversal-key-{suffix}", org_id, payment_two, f"reversal-key-{suffix}", manager_id, sqlstate="23505",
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

    _require_cleanup_identity()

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



@pytest.mark.asyncio
async def test_supplier_payment_worklist_keyset_and_filters_on_postgresql():
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    _require_cleanup_identity()

    database_uri = (
        f"postgresql+asyncpg://{os.getenv('POSTGRES_USER', 'fip_user')}"
        f":{os.getenv('POSTGRES_PASSWORD', 'fip_password')}@{server}"
        f":{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'fip_db')}"
    )
    engine = create_async_engine(database_uri, pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    suffix = uuid4().hex
    organization_id = f"payment-worklist-org-{suffix}"
    other_organization_id = f"payment-worklist-other-org-{suffix}"
    creator_id = f"payment-worklist-creator-{suffix}"
    manager_id = f"payment-worklist-manager-{suffix}"
    other_creator_id = f"payment-worklist-other-creator-{suffix}"
    supplier_id = f"payment-worklist-supplier-{suffix}"
    other_supplier_id = f"payment-worklist-other-supplier-{suffix}"
    invoice_ids = [f"payment-worklist-invoice-{index}-{suffix}" for index in range(1, 4)]
    payment_ids = [f"payment-worklist-payment-{index}-{suffix}" for index in range(1, 4)]
    other_payment_id = f"payment-worklist-other-payment-{suffix}"
    blocker = await _connection(admin=True)

    try:
        await blocker.execute(
            "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE), ($3, $4, TRUE)",
            organization_id,
            f"Payment worklist {suffix}",
            other_organization_id,
            f"Other payment worklist {suffix}",
        )
        await blocker.execute(
            """
            INSERT INTO users (id, email, hashed_password, is_active, is_superuser)
            VALUES ($1, $2, 'integration-only', TRUE, FALSE),
                   ($3, $4, 'integration-only', TRUE, FALSE),
                   ($5, $6, 'integration-only', TRUE, FALSE)
            """,
            creator_id,
            f"payment-worklist-creator-{suffix}@example.test",
            manager_id,
            f"payment-worklist-manager-{suffix}@example.test",
            other_creator_id,
            f"payment-worklist-other-creator-{suffix}@example.test",
        )
        await blocker.execute(
            """
            INSERT INTO suppliers (
                id, organization_id, code, legal_name, is_active, created_by, updated_by
            ) VALUES
                ($1, $2, $3, 'PostgreSQL worklist supplier', TRUE, $4, $4),
                ($5, $6, $7, 'Other tenant worklist supplier', TRUE, $8, $8)
            """,
            supplier_id,
            organization_id,
            f"W{suffix[:12].upper()}",
            creator_id,
            other_supplier_id,
            other_organization_id,
            f"O{suffix[:12].upper()}",
            other_creator_id,
        )

        for index, (invoice_id, amount) in enumerate(
            zip(invoice_ids, ("100.00", "60.00", "40.00"), strict=True),
            start=1,
        ):
            await blocker.execute(
                """
                INSERT INTO supplier_invoices (
                    id, organization_id, supplier_id, invoice_number,
                    invoice_date, due_date, currency_code, subtotal, tax_amount,
                    total_amount, status, created_by, updated_by, approved_by, approved_at
                ) VALUES (
                    $1, $2, $3, $4, DATE '2026-11-01', DATE '2026-12-01',
                    'XAF', $5, 0, $5, 'APPROVED', $6, $7, $7, now()
                )
                """,
                invoice_id,
                organization_id,
                supplier_id,
                f"WORKLIST-{suffix[:10]}-{index}",
                amount,
                creator_id,
                manager_id,
            )

        payment_rows = [
            (
                payment_ids[0],
                "WORKLIST-BANK-100",
                date(2026, 11, 20),
                Decimal("100.00"),
                SupplierPaymentMethod.BANK_TRANSFER.value,
                f"worklist-payment-key-1-{suffix}",
                organization_id,
                supplier_id,
                creator_id,
            ),
            (
                payment_ids[1],
                "WORKLIST-CHEQUE-060",
                date(2026, 11, 19),
                Decimal("60.00"),
                SupplierPaymentMethod.CHEQUE.value,
                f"worklist-payment-key-2-{suffix}",
                organization_id,
                supplier_id,
                creator_id,
            ),
            (
                payment_ids[2],
                "WORKLIST-BANK-040",
                date(2026, 11, 18),
                Decimal("40.00"),
                SupplierPaymentMethod.BANK_TRANSFER.value,
                f"worklist-payment-key-3-{suffix}",
                organization_id,
                supplier_id,
                creator_id,
            ),
        ]
        for payment_id, reference, payment_date, amount, method, key, org_id, sup_id, actor_id in payment_rows:
            await blocker.execute(
                """
                INSERT INTO supplier_payments (
                    id, organization_id, supplier_id, payment_reference, payment_date,
                    currency_code, amount, payment_method, idempotency_key, created_by
                ) VALUES ($1, $2, $3, $4, $5, 'XAF', $6, $7, $8, $9)
                """,
                payment_id,
                org_id,
                sup_id,
                f"{reference}-{suffix[:8]}",
                payment_date,
                amount,
                method,
                key,
                actor_id,
            )
        await blocker.execute(
            """
            INSERT INTO supplier_payments (
                id, organization_id, supplier_id, payment_reference, payment_date,
                currency_code, amount, payment_method, idempotency_key, created_by
            ) VALUES ($1, $2, $3, $4, DATE '2026-11-21', 'EUR', 999,
                      'BANK_TRANSFER', $5, $6)
            """,
            other_payment_id,
            other_organization_id,
            other_supplier_id,
            f"OTHER-WORKLIST-{suffix[:12]}",
            f"other-worklist-payment-key-{suffix}",
            other_creator_id,
        )

        for index, (payment_id, invoice_id, amount) in enumerate(
            zip(payment_ids, invoice_ids, ("100.00", "20.00", "40.00"), strict=True),
            start=1,
        ):
            await blocker.execute(
                """
                INSERT INTO supplier_payment_allocations (
                    id, organization_id, payment_id, invoice_id, supplier_id,
                    amount, idempotency_key, created_by
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                f"payment-worklist-allocation-{index}-{suffix}",
                organization_id,
                payment_id,
                invoice_id,
                supplier_id,
                amount,
                f"payment-worklist-allocation-key-{index}-{suffix}",
                creator_id,
            )
        await blocker.execute(
            """
            INSERT INTO supplier_payment_reversals (
                id, organization_id, payment_id, idempotency_key, reason, reversed_by, reversed_at
            ) VALUES ($1, $2, $3, $4, 'Duplicate instruction', $5, now())
            """,
            f"payment-worklist-reversal-{suffix}",
            organization_id,
            payment_ids[2],
            f"payment-worklist-reversal-key-{suffix}",
            manager_id,
        )

        audit_before = await blocker.fetchval(
            "SELECT count(*) FROM audit_logs WHERE organization_id = $1",
            organization_id,
        )
        async with sessions() as session:
            service = SupplierPaymentService(session)
            first_page = await service.list_payments(organization_id, limit=2)
            assert [item["id"] for item in first_page["items"]] == payment_ids[:2]
            assert first_page["items"][0]["status"] == "FULLY_ALLOCATED"
            assert first_page["items"][1]["status"] == "PARTIALLY_ALLOCATED"
            assert first_page["items"][1]["unapplied_amount"] == Decimal("40.00")
            assert first_page["next_cursor"] is not None

            second_page = await service.list_payments(
                organization_id,
                limit=2,
                cursor=first_page["next_cursor"],
            )
            assert [item["id"] for item in second_page["items"]] == [payment_ids[2]]
            assert second_page["items"][0]["status"] == "REVERSED"
            assert second_page["items"][0]["allocated_amount"] == Decimal("0.00")
            assert second_page["items"][0]["allocation_count"] == 0
            assert second_page["items"][0]["reversal_id"] == f"payment-worklist-reversal-{suffix}"
            assert second_page["items"][0]["reversal_reason"] == "Duplicate instruction"
            assert second_page["items"][0]["reversed_by"] == manager_id
            assert second_page["next_cursor"] is None

            fully_allocated = await service.list_payments(
                organization_id,
                status_filter=SupplierPaymentWorklistStatus.FULLY_ALLOCATED,
            )
            assert [item["id"] for item in fully_allocated["items"]] == [payment_ids[0]]

            bank_transfers = await service.list_payments(
                organization_id,
                payment_method=SupplierPaymentMethod.BANK_TRANSFER.value,
            )
            assert {item["id"] for item in bank_transfers["items"]} == {
                payment_ids[0],
                payment_ids[2],
            }

            inclusive_dates = await service.list_payments(
                organization_id,
                start_date=date(2026, 11, 19),
                end_date=date(2026, 11, 20),
            )
            assert {item["id"] for item in inclusive_dates["items"]} == set(payment_ids[:2])

            tenant_rows = await service.list_payments(organization_id, limit=100)
            assert other_payment_id not in {item["id"] for item in tenant_rows["items"]}

        audit_after = await blocker.fetchval(
            "SELECT count(*) FROM audit_logs WHERE organization_id = $1",
            organization_id,
        )
        assert audit_after == audit_before
    finally:
        await engine.dispose()
        try:
            await blocker.execute("SET session_replication_role = replica")
            organization_ids = [organization_id, other_organization_id]
            for table in (
                "audit_logs",
                "supplier_payment_reversals",
                "supplier_payment_allocations",
                "supplier_payments",
                "supplier_invoices",
                "suppliers",
            ):
                await blocker.execute(
                    f"DELETE FROM {table} WHERE organization_id = ANY($1::text[])",
                    organization_ids,
                )
            await blocker.execute(
                "DELETE FROM users WHERE id = ANY($1::text[])",
                [creator_id, manager_id, other_creator_id],
            )
            await blocker.execute(
                "DELETE FROM organizations WHERE id = ANY($1::text[])",
                organization_ids,
            )
        finally:
            await blocker.execute("SET session_replication_role = origin")
            await blocker.close()


@pytest.mark.asyncio
async def test_supplier_payment_identity_snapshot_is_database_derived_and_immutable():
    conn = await _connection(admin=True)
    transaction = conn.transaction()
    await transaction.start()
    suffix = uuid4().hex
    organization_id = f"payment-identity-org-{suffix}"
    actor_id = f"payment-identity-actor-{suffix}"
    supplier_id = f"payment-identity-supplier-{suffix}"
    payment_id = f"payment-identity-payment-{suffix}"
    try:
        await conn.execute(
            "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
            organization_id,
            f"Payment identity snapshot {suffix}",
        )
        await conn.execute(
            """
            INSERT INTO users (id, email, hashed_password, is_active, is_superuser)
            VALUES ($1, $2, 'integration-only', TRUE, FALSE)
            """,
            actor_id,
            f"payment-identity-{suffix}@example.test",
        )
        await conn.execute(
            """
            INSERT INTO suppliers (
                id, organization_id, code, legal_name, is_active, created_by, updated_by
            ) VALUES ($1, $2, $3, $4, TRUE, $5, $5)
            """,
            supplier_id,
            organization_id,
            f"SUP-{suffix[:12].upper()}",
            "Supplier name at payment time",
            actor_id,
        )
        await conn.execute(
            """
            INSERT INTO supplier_payments (
                id, organization_id, supplier_id, payment_reference, payment_date,
                currency_code, amount, payment_method, idempotency_key, created_by,
                supplier_code_snapshot, supplier_name_snapshot
            ) VALUES ($1, $2, $3, $4, DATE '2026-11-29', 'XAF', 75.00,
                      'BANK_TRANSFER', $5, $6, 'FORGED-SUPPLIER', 'Forged identity')
            """,
            payment_id,
            organization_id,
            supplier_id,
            f"IDENTITY-{suffix[:16].upper()}",
            f"identity-key-{suffix}",
            actor_id,
        )
        original = await conn.fetchrow(
            """
            SELECT supplier_code_snapshot, supplier_name_snapshot
            FROM supplier_payments
            WHERE organization_id = $1 AND id = $2
            """,
            organization_id,
            payment_id,
        )
        assert original["supplier_code_snapshot"] == f"SUP-{suffix[:12].upper()}"
        assert original["supplier_name_snapshot"] == "Supplier name at payment time"

        await conn.execute(
            """
            UPDATE suppliers
            SET code = $1, legal_name = 'Supplier master changed later'
            WHERE organization_id = $2 AND id = $3
            """,
            f"RENAMED-{suffix[:10].upper()}",
            organization_id,
            supplier_id,
        )
        retained = await conn.fetchrow(
            """
            SELECT supplier_code_snapshot, supplier_name_snapshot
            FROM supplier_payments
            WHERE organization_id = $1 AND id = $2
            """,
            organization_id,
            payment_id,
        )
        assert retained["supplier_code_snapshot"] == original["supplier_code_snapshot"]
        assert retained["supplier_name_snapshot"] == original["supplier_name_snapshot"]

        await _expect_rejected(
            conn,
            """
            UPDATE supplier_payments
            SET supplier_code_snapshot = 'TAMPERED'
            WHERE organization_id = $1 AND id = $2
            """,
            organization_id,
            payment_id,
        )
    finally:
        await transaction.rollback()
        await conn.close()


@pytest.mark.asyncio
async def test_concurrent_same_key_supplier_payment_reversal_returns_one_persisted_reversal():
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    _require_cleanup_identity()

    database_uri = (
        f"postgresql+asyncpg://{os.getenv('POSTGRES_USER', 'fip_user')}"
        f":{os.getenv('POSTGRES_PASSWORD', 'fip_password')}@{server}"
        f":{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'fip_db')}"
    )
    engine = create_async_engine(database_uri, pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    suffix = uuid4().hex
    organization_id = f"payment-reversal-org-{suffix}"
    creator_id = f"payment-reversal-creator-{suffix}"
    manager_id = f"payment-reversal-manager-{suffix}"
    supplier_id = f"payment-reversal-supplier-{suffix}"
    payment_id = f"payment-reversal-payment-{suffix}"
    idempotency_key = f"payment-reversal-key-{suffix}"
    payment_reference = f"REV-{suffix[:20].upper()}"
    blocker = await _connection(admin=True)
    lock_transaction = blocker.transaction()
    lock_released = False
    tasks = []
    both_queries_started = asyncio.Event()
    arrivals = 0

    try:
        # Commit the fixture rows first so the service sessions can see the
        # payment; then hold its row lock to queue both reversal requests.
        await blocker.execute(
            "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
            organization_id,
            f"Payment reversal concurrency {suffix}",
        )
        await blocker.execute(
            """
            INSERT INTO users (id, email, hashed_password, is_active, is_superuser)
            VALUES ($1, $2, 'integration-only', TRUE, FALSE),
                   ($3, $4, 'integration-only', TRUE, FALSE)
            """,
            creator_id,
            f"payment-reversal-creator-{suffix}@example.test",
            manager_id,
            f"payment-reversal-manager-{suffix}@example.test",
        )
        await blocker.execute(
            """
            INSERT INTO suppliers (
                id, organization_id, code, legal_name, is_active, created_by, updated_by
            ) VALUES ($1, $2, $3, 'Payment reversal concurrency supplier', TRUE, $4, $4)
            """,
            supplier_id,
            organization_id,
            f"R{suffix[:12].upper()}",
            creator_id,
        )
        await blocker.execute(
            """
            INSERT INTO supplier_payments (
                id, organization_id, supplier_id, payment_reference, payment_date,
                currency_code, amount, payment_method, idempotency_key, created_by
            ) VALUES ($1, $2, $3, $4, DATE '2026-11-29', 'XAF', 125.50,
                      'BANK_TRANSFER', $5, $6)
            """,
            payment_id,
            organization_id,
            supplier_id,
            payment_reference,
            f"payment-create-key-{suffix}",
            creator_id,
        )
        await lock_transaction.start()
        await blocker.fetchrow(
            "SELECT id FROM supplier_payments WHERE organization_id=$1 AND id=$2 FOR UPDATE",
            organization_id,
            payment_id,
        )

        async def reverse_payment():
            nonlocal arrivals
            async with sessions() as session:
                pid_result = await session.execute(text("SELECT pg_backend_pid()"))
                backend_pid = pid_result.scalar_one()
                original_scalar = session.scalar
                first_call = True

                class StartBarrier:
                    def __init__(self, wrapped):
                        self._wrapped = wrapped

                    async def scalar(self, statement, *args, **kwargs):
                        nonlocal arrivals, first_call
                        if first_call:
                            first_call = False
                            arrivals += 1
                            if arrivals == 2:
                                both_queries_started.set()
                        return await original_scalar(statement, *args, **kwargs)

                    def __getattr__(self, name):
                        return getattr(self._wrapped, name)

                service = SupplierPaymentService(StartBarrier(session))
                response = await service.reverse(
                    organization_id,
                    manager_id,
                    payment_id,
                    SupplierPaymentReverse(reason="Concurrent duplicate reversal"),
                    idempotency_key,
                )
                return response, backend_pid

        tasks = [
            asyncio.create_task(reverse_payment()),
            asyncio.create_task(reverse_payment()),
        ]
        await asyncio.wait_for(both_queries_started.wait(), timeout=5)
        await lock_transaction.commit()
        lock_released = True

        first_result, second_result = await asyncio.gather(*tasks)
        first, first_pid = first_result
        second, second_pid = second_result

        assert first_pid != second_pid
        assert first["id"] == second["id"] == payment_id
        assert first["status"] == second["status"] == "REVERSED"
        assert await blocker.fetchval(
            "SELECT count(*) FROM supplier_payment_reversals WHERE organization_id=$1 AND payment_id=$2",
            organization_id,
            payment_id,
        ) == 1
        assert await blocker.fetchval(
            """
            SELECT count(*) FROM audit_logs
            WHERE organization_id=$1 AND action='SUPPLIER_PAYMENT_REVERSED'
            """,
            organization_id,
        ) == 1
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not lock_released:
            try:
                await lock_transaction.rollback()
            except Exception:
                pass
        await engine.dispose()
        try:
            await blocker.execute("SET session_replication_role = replica")
            await blocker.execute(
                "DELETE FROM audit_logs WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM supplier_payment_reversals WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM supplier_payments WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM suppliers WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM users WHERE id=ANY($1::text[])",
                [creator_id, manager_id],
            )
            await blocker.execute(
                "DELETE FROM organizations WHERE id=$1",
                organization_id,
            )
        finally:
            await blocker.execute("SET session_replication_role = origin")
            await blocker.close()


@asynccontextmanager
async def _supplier_bank_preview_session():
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        yield None
        return

    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=os.getenv("POSTGRES_USER", "fip_user"),
            password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
            host=server,
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            database=os.getenv("POSTGRES_DB", "fip_db"),
        ),
        pool_pre_ping=True,
    )
    try:
        async with engine.connect() as connection:
            outer_transaction = await connection.begin()
            try:
                async with AsyncSession(
                    bind=connection,
                    expire_on_commit=False,
                    autoflush=False,
                    join_transaction_mode="create_savepoint",
                ) as session:
                    try:
                        yield session
                    finally:
                        await session.rollback()
            finally:
                if outer_transaction.is_active:
                    await outer_transaction.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_supplier_payment_bank_preview_is_tenant_currency_and_direction_scoped():
    from app.schemas.supplier_payment import SupplierPaymentReverse
    from app.services.supplier_payment_service import SupplierPaymentService
    from app.services.supplier_payment_bank_matching_service import (
        SupplierPaymentBankMatchingService,
    )

    async with _supplier_bank_preview_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        organization_id = f"ap-bank-preview-org-{suffix}"
        foreign_organization_id = f"ap-bank-preview-foreign-org-{suffix}"
        actor_id = f"ap-bank-preview-actor-{suffix}"
        manager_id = f"ap-bank-preview-manager-{suffix}"
        foreign_actor_id = f"ap-bank-preview-foreign-actor-{suffix}"
        supplier_id = f"ap-bank-preview-supplier-{suffix}"
        foreign_supplier_id = f"ap-bank-preview-foreign-supplier-{suffix}"

        bank_accounts = {
            "xaf": f"ap-bank-preview-xaf-{suffix}",
            "eur": f"ap-bank-preview-eur-{suffix}",
            "xaf_second": f"ap-bank-preview-xaf-second-{suffix}",
            "foreign_xaf": f"ap-bank-preview-foreign-xaf-{suffix}",
        }
        ledger_accounts = {
            "xaf": f"ap-bank-preview-ledger-xaf-{suffix}",
            "eur": f"ap-bank-preview-ledger-eur-{suffix}",
            "xaf_second": f"ap-bank-preview-ledger-xaf-second-{suffix}",
            "foreign_xaf": f"ap-bank-preview-ledger-foreign-xaf-{suffix}",
        }

        await session.execute(
            text(
                "INSERT INTO organizations (id, name, is_active) "
                "VALUES (:id, :name, TRUE), (:foreign_id, :foreign_name, TRUE)"
            ),
            {
                "id": organization_id,
                "name": organization_id,
                "foreign_id": foreign_organization_id,
                "foreign_name": foreign_organization_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO users (
                    id, email, full_name, hashed_password, is_active, is_superuser
                ) VALUES
                    (:actor_id, :actor_email, 'AP bank preview actor', 'integration-only', TRUE, FALSE),
                    (:manager_id, :manager_email, 'AP bank preview manager', 'integration-only', TRUE, FALSE),
                    (:foreign_actor_id, :foreign_email, 'Foreign AP bank preview actor', 'integration-only', TRUE, FALSE)
                """
            ),
            {
                "actor_id": actor_id,
                "actor_email": f"{actor_id}@example.invalid",
                "manager_id": manager_id,
                "manager_email": f"{manager_id}@example.invalid",
                "foreign_actor_id": foreign_actor_id,
                "foreign_email": f"{foreign_actor_id}@example.invalid",
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO organization_memberships (
                    id, user_id, organization_id, role, is_active
                ) VALUES
                    (:actor_membership, :actor_id, :organization_id, 'ACCOUNTANT', TRUE),
                    (:manager_membership, :manager_id, :organization_id, 'MANAGER', TRUE),
                    (:foreign_membership, :foreign_actor_id, :foreign_organization_id, 'ACCOUNTANT', TRUE)
                """
            ),
            {
                "actor_membership": f"ap-bank-preview-membership-actor-{suffix}",
                "actor_id": actor_id,
                "organization_id": organization_id,
                "manager_membership": f"ap-bank-preview-membership-manager-{suffix}",
                "manager_id": manager_id,
                "foreign_membership": f"ap-bank-preview-membership-foreign-{suffix}",
                "foreign_actor_id": foreign_actor_id,
                "foreign_organization_id": foreign_organization_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO suppliers (
                    id, organization_id, code, legal_name, is_active, created_by, updated_by
                ) VALUES
                    (:supplier_id, :organization_id, :supplier_code, 'AP preview supplier', TRUE, :actor_id, :actor_id),
                    (:foreign_supplier_id, :foreign_organization_id, :foreign_supplier_code,
                     'Foreign AP preview supplier', TRUE, :foreign_actor_id, :foreign_actor_id)
                """
            ),
            {
                "supplier_id": supplier_id,
                "organization_id": organization_id,
                "supplier_code": f"S{suffix[:12].upper()}",
                "actor_id": actor_id,
                "foreign_supplier_id": foreign_supplier_id,
                "foreign_organization_id": foreign_organization_id,
                "foreign_supplier_code": f"F{suffix[:12].upper()}",
                "foreign_actor_id": foreign_actor_id,
            },
        )

        for key, currency, owner_id in (
            ("xaf", "XAF", organization_id),
            ("eur", "EUR", organization_id),
            ("xaf_second", "XAF", organization_id),
            ("foreign_xaf", "XAF", foreign_organization_id),
        ):
            await session.execute(
                text(
                    """
                    INSERT INTO accounts (
                        id, organization_id, code, name, is_active, account_type, level, path
                    ) VALUES (
                        :id, :organization_id, :code, 'Bank preview ledger account',
                        TRUE, 'ASSET', 1, '/BANK/AP-PREVIEW/'
                    )
                    """
                ),
                {
                    "id": ledger_accounts[key],
                    "organization_id": owner_id,
                    "code": f"B{suffix[:8].upper()}{key.upper()}",
                },
            )
            await session.execute(
                text(
                    """
                    INSERT INTO treasury_bank_accounts (
                        id, organization_id, ledger_account_id, bank_name,
                        account_name, currency_code, is_active, created_by
                    ) VALUES (
                        :id, :organization_id, :ledger_account_id, 'Integration bank',
                        :account_name, :currency_code, TRUE, :actor_id
                    )
                    """
                ),
                {
                    "id": bank_accounts[key],
                    "organization_id": owner_id,
                    "ledger_account_id": ledger_accounts[key],
                    "account_name": f"AP preview {key}",
                    "currency_code": currency,
                    "actor_id": foreign_actor_id if key == "foreign_xaf" else actor_id,
                },
            )

        payment_ids = {
            "exact": f"ap-bank-preview-payment-exact-{suffix}",
            "conflict": f"ap-bank-preview-payment-conflict-{suffix}",
            "cash": f"ap-bank-preview-payment-cash-{suffix}",
            "reversed": f"ap-bank-preview-payment-reversed-{suffix}",
            "evidence": f"ap-bank-preview-payment-evidence-{suffix}",
            "none": f"ap-bank-preview-payment-none-{suffix}",
        }
        payment_specs = (
            ("exact", "SUP-TRF-EXACT", date(2026, 11, 20), "125.50", "BANK_TRANSFER"),
            ("conflict", "SUP-TRF-CONFLICT", date(2026, 11, 21), "50.00", "BANK_TRANSFER"),
            ("cash", "SUP-CASH", date(2026, 11, 20), "20.00", "CASH"),
            ("reversed", "SUP-TRF-REVERSED", date(2026, 11, 20), "30.00", "BANK_TRANSFER"),
            ("evidence", "SUP-TRF-EVIDENCE", date(2026, 11, 22), "15.00", "BANK_TRANSFER"),
            ("none", "SUP-TRF-NONE", date(2026, 11, 23), "10.00", "BANK_TRANSFER"),
        )
        for key, reference, payment_date, amount, method in payment_specs:
            await session.execute(
                text(
                    """
                    INSERT INTO supplier_payments (
                        id, organization_id, supplier_id, payment_reference,
                        payment_date, currency_code, amount, payment_method,
                        idempotency_key, created_by
                    ) VALUES (
                        :id, :organization_id, :supplier_id, :reference,
                        :payment_date, 'XAF', :amount, :method, :idempotency_key, :actor_id
                    )
                    """
                ),
                {
                    "id": payment_ids[key],
                    "organization_id": organization_id,
                    "supplier_id": supplier_id,
                    "reference": reference,
                    "payment_date": payment_date,
                    "amount": amount,
                    "method": method,
                    "idempotency_key": f"ap-bank-preview-key-{key}-{suffix}",
                    "actor_id": actor_id,
                },
            )

        await session.execute(
            text(
                """
                INSERT INTO supplier_payment_reversals (
                    id, organization_id, payment_id, idempotency_key,
                    reason, reversed_by, reversed_at
                ) VALUES (
                    :id, :organization_id, :payment_id, :idempotency_key,
                    'Reversed before bank reconciliation preview', :manager_id, now()
                )
                """
            ),
            {
                "id": f"ap-bank-preview-reversal-{suffix}",
                "organization_id": organization_id,
                "payment_id": payment_ids["reversed"],
                "idempotency_key": f"ap-bank-preview-reversal-key-{suffix}",
                "manager_id": manager_id,
            },
        )

        async def add_bank_movement(
            *,
            bank_account_id: str,
            owner_id: str,
            importer_id: str,
            key: str,
            amount: str,
            transaction_date: date,
            reference: str,
            source_available: bool = True,
        ) -> str:
            import_id = f"ap-bank-preview-import-{key}-{suffix}"
            transaction_id = f"ap-bank-preview-transaction-{key}-{suffix}"
            external_id = f"EXT-{key}-{suffix[:10]}"
            source_content = b"original statement bytes" if source_available else None
            content_hash = hashlib.sha256(
                source_content if source_content is not None else b"original statement omitted"
            ).hexdigest()
            await session.execute(
                text(
                    """
                    INSERT INTO bank_statement_imports (
                        id, organization_id, treasury_bank_account_id, imported_by_user_id,
                        idempotency_key, content_hash, source_filename, source_content,
                        source_size_bytes, format_version, row_count, imported_count,
                        duplicate_count, status
                    ) VALUES (
                        :id, :organization_id, :bank_account_id, :importer_id,
                        :idempotency_key, :content_hash, 'statement.csv', :source_content,
                        :source_size_bytes, 'CSV_V1', 1, 1, 0, 'COMPLETED'
                    )
                    """
                ),
                {
                    "id": import_id,
                    "organization_id": owner_id,
                    "bank_account_id": bank_account_id,
                    "importer_id": importer_id,
                    "idempotency_key": f"ap-bank-preview-import-key-{key}-{suffix}",
                    "content_hash": content_hash,
                    "source_content": source_content,
                    "source_size_bytes": len(source_content) if source_content is not None else None,
                },
            )
            await session.execute(
                text(
                    """
                    INSERT INTO bank_transactions (
                        id, organization_id, treasury_bank_account_id, source_import_id,
                        transaction_date, value_date, amount, description, reference,
                        external_id, row_hash
                    ) VALUES (
                        :id, :organization_id, :bank_account_id, :import_id,
                        :transaction_date, NULL, :amount, 'AP bank preview movement',
                        :reference, :external_id, :row_hash
                    )
                    """
                ),
                {
                    "id": transaction_id,
                    "organization_id": owner_id,
                    "bank_account_id": bank_account_id,
                    "import_id": import_id,
                    "transaction_date": transaction_date,
                    "amount": amount,
                    "reference": reference,
                    "external_id": external_id,
                    "row_hash": hashlib.sha256(external_id.encode("utf-8")).hexdigest(),
                },
            )
            await session.execute(
                text(
                    """
                    INSERT INTO bank_statement_import_lines (
                        id, organization_id, statement_import_id, line_number,
                        external_id, bank_transaction_id, row_hash, status
                    ) VALUES (
                        :id, :organization_id, :import_id, 2,
                        :external_id, :transaction_id, :row_hash, 'IMPORTED'
                    )
                    """
                ),
                {
                    "id": f"ap-bank-preview-line-{key}-{suffix}",
                    "organization_id": owner_id,
                    "import_id": import_id,
                    "external_id": external_id,
                    "transaction_id": transaction_id,
                    "row_hash": hashlib.sha256(external_id.encode("utf-8")).hexdigest(),
                },
            )
            return transaction_id

        exact_transaction_id = await add_bank_movement(
            bank_account_id=bank_accounts["xaf"],
            owner_id=organization_id,
            importer_id=actor_id,
            key="exact-debit",
            amount="-125.50",
            transaction_date=date(2026, 11, 20),
            reference="SUP-TRF-EXACT",
        )
        credit_transaction_id = await add_bank_movement(
            bank_account_id=bank_accounts["xaf"],
            owner_id=organization_id,
            importer_id=actor_id,
            key="same-reference-credit",
            amount="125.50",
            transaction_date=date(2026, 11, 20),
            reference="SUP-TRF-EXACT",
        )
        foreign_currency_transaction_id = await add_bank_movement(
            bank_account_id=bank_accounts["eur"],
            owner_id=organization_id,
            importer_id=actor_id,
            key="wrong-currency-debit",
            amount="-125.50",
            transaction_date=date(2026, 11, 20),
            reference="SUP-TRF-EXACT",
        )
        foreign_tenant_transaction_id = await add_bank_movement(
            bank_account_id=bank_accounts["foreign_xaf"],
            owner_id=foreign_organization_id,
            importer_id=foreign_actor_id,
            key="foreign-tenant-debit",
            amount="-125.50",
            transaction_date=date(2026, 11, 20),
            reference="SUP-TRF-EXACT",
        )
        conflict_transaction_id = await add_bank_movement(
            bank_account_id=bank_accounts["xaf"],
            owner_id=organization_id,
            importer_id=actor_id,
            key="reference-conflict-debit",
            amount="-45.00",
            transaction_date=date(2026, 11, 20),
            reference="SUP-TRF-CONFLICT",
        )
        await add_bank_movement(
            bank_account_id=bank_accounts["xaf"],
            owner_id=organization_id,
            importer_id=actor_id,
            key="missing-source-evidence-debit",
            amount="-15.00",
            transaction_date=date(2026, 11, 22),
            reference="SUP-TRF-EVIDENCE",
            source_available=False,
        )

        audit_before = await session.scalar(
            text("SELECT count(*) FROM audit_logs WHERE organization_id = :organization_id"),
            {"organization_id": organization_id},
        )
        service = SupplierPaymentBankMatchingService(session)

        exact_preview = await service.preview(organization_id, payment_ids["exact"])
        assert exact_preview.status == "CANDIDATE_FOUND"
        assert exact_preview.candidate_count == 1
        assert [candidate.bank_transaction_id for candidate in exact_preview.candidates] == [
            exact_transaction_id
        ]
        exact_candidate = exact_preview.candidates[0]
        assert exact_candidate.bank_amount == Decimal("-125.50")
        assert exact_candidate.amount_difference == Decimal("0.00")
        assert exact_candidate.reference_match is True
        assert exact_candidate.amount_match is True
        assert exact_candidate.date_match is True
        assert exact_candidate.currency_match is True
        assert exact_candidate.source_available is True
        assert exact_candidate.source_line_available is True
        assert exact_candidate.source_line_number == 2
        assert exact_candidate.source_line_status == "IMPORTED"
        assert exact_candidate.source_row_hash == hashlib.sha256(
            exact_candidate.external_id.encode("utf-8")
        ).hexdigest()
        assert exact_candidate.match_basis == "REFERENCE_AMOUNT_DATE"
        assert exact_preview.automatic_match_created is False
        assert credit_transaction_id not in {
            candidate.bank_transaction_id for candidate in exact_preview.candidates
        }
        assert foreign_currency_transaction_id not in {
            candidate.bank_transaction_id for candidate in exact_preview.candidates
        }
        assert foreign_tenant_transaction_id not in {
            candidate.bank_transaction_id for candidate in exact_preview.candidates
        }

        second_exact_transaction_id = await add_bank_movement(
            bank_account_id=bank_accounts["xaf_second"],
            owner_id=organization_id,
            importer_id=actor_id,
            key="second-exact-debit",
            amount="-125.50",
            transaction_date=date(2026, 11, 20),
            reference="UNRELATED-BANK-REFERENCE",
        )
        # Deferred import-line count triggers are checked only after every
        # movement and its immutable source line have been inserted.
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        ambiguous_preview = await service.preview(
            organization_id, payment_ids["exact"], limit=20
        )
        assert ambiguous_preview.status == "AMBIGUOUS"
        assert ambiguous_preview.candidate_count == 2
        assert ambiguous_preview.candidates_truncated is False
        assert {
            candidate.bank_transaction_id for candidate in ambiguous_preview.candidates
        } == {exact_transaction_id, second_exact_transaction_id}
        assert "MULTIPLE_BANK_DEBIT_CANDIDATES" in ambiguous_preview.blockers

        truncated_preview = await service.preview(
            organization_id, payment_ids["exact"], limit=1
        )
        assert truncated_preview.status == "AMBIGUOUS"
        assert truncated_preview.candidate_count == 2
        assert truncated_preview.candidates_truncated is True
        assert len(truncated_preview.candidates) == 1
        assert "BANK_DEBIT_CANDIDATES_TRUNCATED" in truncated_preview.blockers

        conflict_preview = await service.preview(organization_id, payment_ids["conflict"])
        assert conflict_preview.status == "REFERENCE_CONFLICT"
        assert conflict_preview.candidate_count == 1
        assert conflict_preview.candidates[0].bank_transaction_id == conflict_transaction_id
        assert conflict_preview.candidates[0].amount_difference == Decimal("-5.00")
        assert conflict_preview.candidates[0].date_difference_days == -1
        assert "BANK_DEBIT_AMOUNT_MISMATCH" in conflict_preview.blockers
        assert "BANK_DEBIT_DATE_MISMATCH" in conflict_preview.blockers

        no_candidate_preview = await service.preview(
            organization_id, payment_ids["none"]
        )
        assert no_candidate_preview.status == "NO_CANDIDATE"
        assert no_candidate_preview.candidate_count == 0
        assert "NO_ELIGIBLE_BANK_DEBIT_CANDIDATE" in no_candidate_preview.blockers

        evidence_preview = await service.preview(organization_id, payment_ids["evidence"])
        assert evidence_preview.status == "EVIDENCE_INCOMPLETE"
        assert evidence_preview.candidates[0].source_available is False
        assert evidence_preview.candidates[0].source_line_available is True
        assert evidence_preview.candidates[0].source_line_number == 2
        assert "ORIGINAL_BANK_STATEMENT_SOURCE_UNAVAILABLE" in evidence_preview.blockers

        cash_preview = await service.preview(organization_id, payment_ids["cash"])
        assert cash_preview.status == "NOT_APPLICABLE"
        assert "PAYMENT_METHOD_NOT_BANK_TRANSFER" in cash_preview.blockers
        reversed_preview = await service.preview(organization_id, payment_ids["reversed"])
        assert reversed_preview.status == "NOT_APPLICABLE"
        assert reversed_preview.payment_reversed is True
        assert "PAYMENT_ALREADY_REVERSED" in reversed_preview.blockers

        audit_after = await session.scalar(
            text("SELECT count(*) FROM audit_logs WHERE organization_id = :organization_id"),
            {"organization_id": organization_id},
        )
        assert audit_after == audit_before


@pytest.mark.asyncio
async def test_supplier_payment_bank_reconciliation_event_guards_are_deployed():
    conn = await _connection()
    try:
        expected_constraints = {
            "uq_supplier_payment_bank_rec_events_org_id",
            "uq_supplier_payment_bank_rec_events_org_transaction_id",
            "uq_supplier_payment_bank_rec_events_org_transaction_sequence",
            "uq_supplier_payment_bank_rec_events_idempotency",
            "ck_supplier_payment_bank_rec_events_sequence_positive",
            "ck_supplier_payment_bank_rec_events_type",
            "ck_supplier_payment_bank_rec_events_idempotency_not_blank",
            "ck_supplier_payment_bank_rec_events_proposal_evidence",
            "ck_supplier_payment_bank_rec_events_reason",
        }
        rows = await conn.fetch(
            "SELECT conname, convalidated FROM pg_constraint WHERE conname=ANY($1::text[])",
            list(expected_constraints),
        )
        assert {row["conname"] for row in rows if row["convalidated"]} == expected_constraints

        expected_triggers = {
            "trg_supplier_payment_bank_reconciliation_event_guard",
            "trg_supplier_payment_bank_reconciliation_events_append_only",
            "trg_supplier_payment_reversal_reconciliation_guard",
        }
        rows = await conn.fetch(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgname=ANY($1::text[])",
            list(expected_triggers),
        )
        assert {row["tgname"] for row in rows} == expected_triggers
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_supplier_payment_bank_reconciliation_lifecycle_is_idempotent_and_maker_checker():
    from fastapi import HTTPException

    from app.schemas.supplier_payment import SupplierPaymentReverse
    from app.services.supplier_payment_bank_matching_service import (
        SupplierPaymentBankMatchingService,
    )
    from app.services.supplier_payment_reconciliation_service import (
        SupplierPaymentReconciliationService,
    )

    async with _supplier_bank_preview_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        organization_id = f"ap-reconciliation-org-{suffix}"
        actor_id = f"ap-reconciliation-accountant-{suffix}"
        manager_id = f"ap-reconciliation-manager-{suffix}"
        supplier_id = f"ap-reconciliation-supplier-{suffix}"
        payment_id = f"ap-reconciliation-payment-{suffix}"
        second_payment_id = f"ap-reconciliation-second-payment-{suffix}"
        ledger_account_id = f"ap-reconciliation-ledger-{suffix}"
        bank_account_id = f"ap-reconciliation-bank-{suffix}"
        import_id = f"ap-reconciliation-import-{suffix}"
        transaction_id = f"ap-reconciliation-transaction-{suffix}"
        external_id = f"AP-EXT-{suffix[:12]}"
        payment_reference = f"AP-PAY-{suffix[:12].upper()}"
        payment_date = date(2026, 11, 20)
        source_content = b"retained original bank statement bytes for AP reconciliation"
        content_hash = hashlib.sha256(source_content).hexdigest()
        row_hash = hashlib.sha256(b"canonical imported AP bank row").hexdigest()

        await session.execute(
            text(
                "INSERT INTO organizations (id, name, is_active) VALUES (:id, :name, TRUE)"
            ),
            {"id": organization_id, "name": organization_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO users (
                    id, email, full_name, hashed_password, is_active, is_superuser
                ) VALUES
                    (:actor_id, :actor_email, 'AP reconciliation accountant', 'integration-only', TRUE, FALSE),
                    (:manager_id, :manager_email, 'AP reconciliation manager', 'integration-only', TRUE, FALSE)
                """
            ),
            {
                "actor_id": actor_id,
                "actor_email": f"{actor_id}@example.invalid",
                "manager_id": manager_id,
                "manager_email": f"{manager_id}@example.invalid",
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO organization_memberships (
                    id, user_id, organization_id, role, is_active
                ) VALUES
                    (:actor_membership, :actor_id, :organization_id, 'ACCOUNTANT', TRUE),
                    (:manager_membership, :manager_id, :organization_id, 'MANAGER', TRUE)
                """
            ),
            {
                "actor_membership": f"ap-reconciliation-membership-a-{suffix}",
                "actor_id": actor_id,
                "organization_id": organization_id,
                "manager_membership": f"ap-reconciliation-membership-m-{suffix}",
                "manager_id": manager_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO suppliers (
                    id, organization_id, code, legal_name, is_active, created_by, updated_by
                ) VALUES (
                    :id, :organization_id, :code, 'AP reconciliation supplier',
                    TRUE, :actor_id, :actor_id
                )
                """
            ),
            {
                "id": supplier_id,
                "organization_id": organization_id,
                "code": f"R{suffix[:12].upper()}",
                "actor_id": actor_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO accounts (
                    id, organization_id, code, name, is_active, account_type, level, path
                ) VALUES (
                    :id, :organization_id, :code, 'AP reconciliation bank ledger',
                    TRUE, 'ASSET', 1, '/BANK/AP-RECONCILIATION/'
                )
                """
            ),
            {
                "id": ledger_account_id,
                "organization_id": organization_id,
                "code": f"BR{suffix[:10].upper()}",
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO treasury_bank_accounts (
                    id, organization_id, ledger_account_id, bank_name, account_name,
                    currency_code, is_active, created_by
                ) VALUES (
                    :id, :organization_id, :ledger_account_id, 'Integration bank',
                    'AP reconciliation account', 'XAF', TRUE, :actor_id
                )
                """
            ),
            {
                "id": bank_account_id,
                "organization_id": organization_id,
                "ledger_account_id": ledger_account_id,
                "actor_id": actor_id,
            },
        )
        for target_payment_id, reference, key in (
            (payment_id, payment_reference, f"payment-key-{suffix}"),
            (second_payment_id, f"{payment_reference}-OTHER", f"payment-key-2-{suffix}"),
        ):
            await session.execute(
                text(
                    """
                    INSERT INTO supplier_payments (
                        id, organization_id, supplier_id, payment_reference,
                        payment_date, currency_code, amount, payment_method,
                        idempotency_key, created_by
                    ) VALUES (
                        :id, :organization_id, :supplier_id, :reference,
                        :payment_date, 'XAF', 100, 'BANK_TRANSFER', :idempotency_key, :actor_id
                    )
                    """
                ),
                {
                    "id": target_payment_id,
                    "organization_id": organization_id,
                    "supplier_id": supplier_id,
                    "reference": reference,
                    "payment_date": payment_date,
                    "idempotency_key": key,
                    "actor_id": actor_id,
                },
            )

        await session.execute(
            text(
                """
                INSERT INTO bank_statement_imports (
                    id, organization_id, treasury_bank_account_id, imported_by_user_id,
                    idempotency_key, content_hash, source_filename, source_content,
                    source_size_bytes, format_version, row_count, imported_count,
                    duplicate_count, status
                ) VALUES (
                    :id, :organization_id, :bank_account_id, :actor_id,
                    :idempotency_key, :content_hash, 'ap-reconciliation.csv', :source_content,
                    :source_size_bytes, 'CSV_V1', 1, 1, 0, 'COMPLETED'
                )
                """
            ),
            {
                "id": import_id,
                "organization_id": organization_id,
                "bank_account_id": bank_account_id,
                "actor_id": actor_id,
                "idempotency_key": f"import-key-{suffix}",
                "content_hash": content_hash,
                "source_content": source_content,
                "source_size_bytes": len(source_content),
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO bank_transactions (
                    id, organization_id, treasury_bank_account_id, source_import_id,
                    transaction_date, value_date, amount, description, reference,
                    external_id, row_hash
                ) VALUES (
                    :id, :organization_id, :bank_account_id, :import_id,
                    :transaction_date, NULL, -100, 'AP reconciliation debit',
                    :reference, :external_id, :row_hash
                )
                """
            ),
            {
                "id": transaction_id,
                "organization_id": organization_id,
                "bank_account_id": bank_account_id,
                "import_id": import_id,
                "transaction_date": payment_date,
                "reference": payment_reference,
                "external_id": external_id,
                "row_hash": row_hash,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO bank_statement_import_lines (
                    id, organization_id, statement_import_id, line_number,
                    external_id, bank_transaction_id, row_hash, status
                ) VALUES (
                    :id, :organization_id, :import_id, 2,
                    :external_id, :transaction_id, :row_hash, 'IMPORTED'
                )
                """
            ),
            {
                "id": f"ap-reconciliation-line-{suffix}",
                "organization_id": organization_id,
                "import_id": import_id,
                "external_id": external_id,
                "transaction_id": transaction_id,
                "row_hash": row_hash,
            },
        )

        preview_service = SupplierPaymentBankMatchingService(session)
        reconciliation_service = SupplierPaymentReconciliationService(session)
        initial_preview = await preview_service.preview(organization_id, payment_id)
        assert initial_preview.status == "CANDIDATE_FOUND"
        assert initial_preview.candidates[0].source_line_available is True

        proposal = await reconciliation_service.propose(
            organization_id,
            actor_id,
            payment_id,
            transaction_id,
            f"proposal-1-{suffix}",
        )
        assert proposal["event_type"] == "PROPOSED"
        assert proposal["event_sequence"] == 1

        proposal_retry = await reconciliation_service.propose(
            organization_id,
            actor_id,
            payment_id,
            transaction_id,
            f"proposal-1-{suffix}",
        )
        assert proposal_retry["id"] == proposal["id"]

        pending_preview = await preview_service.preview(organization_id, payment_id)
        assert pending_preview.status == "RECONCILIATION_PENDING"
        assert pending_preview.candidates[0].reconciliation_event_id == proposal["id"]

        with pytest.raises(HTTPException) as same_actor_confirmation:
            await reconciliation_service.confirm(
                organization_id,
                actor_id,
                payment_id,
                transaction_id,
                proposal["id"],
                f"same-actor-confirm-{suffix}",
            )
        assert same_actor_confirmation.value.status_code == 403

        with pytest.raises(HTTPException) as second_payment_conflict:
            await reconciliation_service.propose(
                organization_id,
                actor_id,
                second_payment_id,
                transaction_id,
                f"second-payment-proposal-{suffix}",
            )
        assert second_payment_conflict.value.status_code == 409

        rejection = await reconciliation_service.reject(
            organization_id,
            manager_id,
            payment_id,
            transaction_id,
            proposal["id"],
            f"reject-1-{suffix}",
            "Independent reviewer rejected the first proposal",
        )
        assert rejection["event_type"] == "REJECTED"
        assert rejection["event_sequence"] == 2

        rejection_retry = await reconciliation_service.reject(
            organization_id,
            manager_id,
            payment_id,
            transaction_id,
            proposal["id"],
            f"reject-1-{suffix}",
            "Independent reviewer rejected the first proposal",
        )
        assert rejection_retry["id"] == rejection["id"]

        second_proposal = await reconciliation_service.propose(
            organization_id,
            actor_id,
            payment_id,
            transaction_id,
            f"proposal-2-{suffix}",
        )
        assert second_proposal["event_sequence"] == 3

        confirmation = await reconciliation_service.confirm(
            organization_id,
            manager_id,
            payment_id,
            transaction_id,
            second_proposal["id"],
            f"confirm-1-{suffix}",
        )
        assert confirmation["event_type"] == "CONFIRMED"
        assert confirmation["event_sequence"] == 4

        confirmation_retry = await reconciliation_service.confirm(
            organization_id,
            manager_id,
            payment_id,
            transaction_id,
            second_proposal["id"],
            f"confirm-1-{suffix}",
        )
        assert confirmation_retry["id"] == confirmation["id"]

        # The database trigger must enforce the same invariant as the service:
        # an active bank reconciliation cannot be bypassed with a direct reversal insert.
        from sqlalchemy.exc import DBAPIError

        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        """
                        INSERT INTO supplier_payment_reversals (
                            id, organization_id, payment_id, idempotency_key,
                            reason, reversed_by, reversed_at
                        ) VALUES (
                            :id, :organization_id, :payment_id, :idempotency_key,
                            :reason, :reversed_by, now()
                        )
                        """
                    ),
                    {
                        "id": f"direct-reversal-blocked-{suffix}",
                        "organization_id": organization_id,
                        "payment_id": payment_id,
                        "idempotency_key": f"direct-reversal-key-{suffix}",
                        "reason": "Must be blocked while reconciliation is active",
                        "reversed_by": manager_id,
                    },
                )

        confirmed_preview = await preview_service.preview(organization_id, payment_id)
        assert confirmed_preview.status == "ALREADY_RECONCILED"
        assert confirmed_preview.requires_human_confirmation is False

        payment_service = SupplierPaymentService(session)
        with pytest.raises(HTTPException) as active_match_blocks_payment_reversal:
            await payment_service.reverse(
                organization_id,
                manager_id,
                payment_id,
                SupplierPaymentReverse(reason="Attempted before bank reconciliation reversal"),
                f"payment-reversal-blocked-{suffix}",
            )
        assert active_match_blocks_payment_reversal.value.status_code == 409

        reversal = await reconciliation_service.reverse(
            organization_id,
            actor_id,
            payment_id,
            transaction_id,
            confirmation["id"],
            f"reconciliation-reversal-{suffix}",
            "Independent reviewer reversed the bank reconciliation",
        )
        assert reversal["event_type"] == "REVERSED"
        assert reversal["event_sequence"] == 5

        reversal_retry = await reconciliation_service.reverse(
            organization_id,
            actor_id,
            payment_id,
            transaction_id,
            confirmation["id"],
            f"reconciliation-reversal-{suffix}",
            "Independent reviewer reversed the bank reconciliation",
        )
        assert reversal_retry["id"] == reversal["id"]

        available_preview = await preview_service.preview(organization_id, payment_id)
        assert available_preview.status == "CANDIDATE_FOUND"

        payment_response = await payment_service.reverse(
            organization_id,
            manager_id,
            payment_id,
            SupplierPaymentReverse(reason="Payment reversed after reconciliation reversal"),
            f"payment-reversal-allowed-{suffix}",
        )
        assert payment_response["status"] == "REVERSED"

        reversed_payment_preview = await preview_service.preview(organization_id, payment_id)
        assert reversed_payment_preview.status == "NOT_APPLICABLE"

        history = await reconciliation_service.history(organization_id, payment_id)
        assert [event["event_type"] for event in history] == [
            "PROPOSED",
            "REJECTED",
            "PROPOSED",
            "CONFIRMED",
            "REVERSED",
        ]
        assert [event["event_sequence"] for event in history] == [1, 2, 3, 4, 5]

        audit_count = await session.scalar(
            text("SELECT count(*) FROM audit_logs WHERE organization_id = :organization_id"),
            {"organization_id": organization_id},
        )
        assert audit_count == 6

        from sqlalchemy.exc import DBAPIError

        savepoint = await session.begin_nested()
        try:
            with pytest.raises(DBAPIError):
                await session.execute(
                    text(
                        "UPDATE supplier_payment_bank_reconciliation_events "
                        "SET reason = 'tampered' WHERE id = :event_id"
                    ),
                    {"event_id": proposal["id"]},
                )
        finally:
            await savepoint.rollback()


async def _create_supplier_reconciliation_concurrency_fixture(
    conn: asyncpg.Connection,
    suffix: str,
    payment_specs: list[tuple[str, str]],
) -> dict:
    organization_id = f"ap-reconciliation-concurrency-org-{suffix}"
    actor_id = f"ap-reconciliation-concurrency-accountant-{suffix}"
    manager_id = f"ap-reconciliation-concurrency-manager-{suffix}"
    supplier_id = f"ap-reconciliation-concurrency-supplier-{suffix}"
    ledger_account_id = f"ap-reconciliation-concurrency-ledger-{suffix}"
    bank_account_id = f"ap-reconciliation-concurrency-bank-{suffix}"
    payment_ids = {
        key: f"ap-reconciliation-concurrency-payment-{key}-{suffix}"
        for key, _ in payment_specs
    }

    transaction = conn.transaction()
    await transaction.start()
    try:
        await conn.execute(
            "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
            organization_id,
            f"AP reconciliation concurrency {suffix}",
        )
        await conn.execute(
            """
            INSERT INTO users (id, email, full_name, hashed_password, is_active, is_superuser)
            VALUES
                ($1, $2, 'AP reconciliation accountant', 'integration-only', TRUE, FALSE),
                ($3, $4, 'AP reconciliation manager', 'integration-only', TRUE, FALSE)
            """,
            actor_id,
            f"{actor_id}@example.invalid",
            manager_id,
            f"{manager_id}@example.invalid",
        )
        await conn.execute(
            """
            INSERT INTO organization_memberships (id, user_id, organization_id, role, is_active)
            VALUES
                ($1, $2, $3, 'ACCOUNTANT', TRUE),
                ($4, $5, $3, 'MANAGER', TRUE)
            """,
            f"ap-reconciliation-concurrency-membership-a-{suffix}",
            actor_id,
            organization_id,
            f"ap-reconciliation-concurrency-membership-m-{suffix}",
            manager_id,
        )
        await conn.execute(
            """
            INSERT INTO suppliers (
                id, organization_id, code, legal_name, is_active, created_by, updated_by
            ) VALUES ($1, $2, $3, 'AP reconciliation concurrency supplier', TRUE, $4, $4)
            """,
            supplier_id,
            organization_id,
            f"C{suffix[:12].upper()}",
            actor_id,
        )
        await conn.execute(
            """
            INSERT INTO accounts (
                id, organization_id, code, name, is_active, account_type, level, path
            ) VALUES ($1, $2, $3, 'AP reconciliation concurrency bank ledger',
                      TRUE, 'ASSET', 1, '/BANK/AP-RECONCILIATION-CONCURRENCY/')
            """,
            ledger_account_id,
            organization_id,
            f"CC{suffix[:10].upper()}",
        )
        await conn.execute(
            """
            INSERT INTO treasury_bank_accounts (
                id, organization_id, ledger_account_id, bank_name, account_name,
                currency_code, is_active, created_by
            ) VALUES ($1, $2, $3, 'Integration bank', 'AP concurrency account',
                      'XAF', TRUE, $4)
            """,
            bank_account_id,
            organization_id,
            ledger_account_id,
            actor_id,
        )
        for key, reference in payment_specs:
            await conn.execute(
                """
                INSERT INTO supplier_payments (
                    id, organization_id, supplier_id, payment_reference, payment_date,
                    currency_code, amount, payment_method, idempotency_key, created_by
                ) VALUES ($1, $2, $3, $4, DATE '2026-11-20', 'XAF', 100.00,
                          'BANK_TRANSFER', $5, $6)
                """,
                payment_ids[key],
                organization_id,
                supplier_id,
                reference,
                f"ap-reconciliation-concurrency-payment-key-{key}-{suffix}",
                actor_id,
            )
        await transaction.commit()
    except Exception:
        await transaction.rollback()
        raise

    return {
        "organization_id": organization_id,
        "actor_id": actor_id,
        "manager_id": manager_id,
        "supplier_id": supplier_id,
        "ledger_account_id": ledger_account_id,
        "bank_account_id": bank_account_id,
        "payment_ids": payment_ids,
        "payment_date": date(2026, 11, 20),
    }


async def _insert_supplier_reconciliation_concurrency_movement(
    conn: asyncpg.Connection,
    fixture: dict,
    suffix: str,
    key: str,
    reference: str,
) -> str:
    import_id = f"ap-reconciliation-concurrency-import-{key}-{suffix}"
    transaction_id = f"ap-reconciliation-concurrency-transaction-{key}-{suffix}"
    external_id = f"AP-CONCURRENCY-{key.upper()}-{suffix[:10]}"
    source_content = f"retained bank statement bytes:{suffix}:{key}".encode("utf-8")
    content_hash = hashlib.sha256(source_content).hexdigest()
    row_hash = hashlib.sha256(f"canonical bank row:{suffix}:{key}".encode("utf-8")).hexdigest()

    transaction = conn.transaction()
    await transaction.start()
    try:
        await conn.execute(
            """
            INSERT INTO bank_statement_imports (
                id, organization_id, treasury_bank_account_id, imported_by_user_id,
                idempotency_key, content_hash, source_filename, source_content,
                source_size_bytes, format_version, row_count, imported_count,
                duplicate_count, status
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, 'CSV_V1', 1, 1, 0, 'COMPLETED'
            )
            """,
            import_id,
            fixture["organization_id"],
            fixture["bank_account_id"],
            fixture["actor_id"],
            f"ap-reconciliation-concurrency-import-key-{key}-{suffix}",
            content_hash,
            f"{key}.csv",
            source_content,
            len(source_content),
        )
        await conn.execute(
            """
            INSERT INTO bank_transactions (
                id, organization_id, treasury_bank_account_id, source_import_id,
                transaction_date, value_date, amount, description, reference,
                external_id, row_hash
            ) VALUES ($1, $2, $3, $4, DATE '2026-11-20', NULL, -100.00,
                      'AP reconciliation concurrency debit', $5, $6, $7)
            """,
            transaction_id,
            fixture["organization_id"],
            fixture["bank_account_id"],
            import_id,
            reference,
            external_id,
            row_hash,
        )
        await conn.execute(
            """
            INSERT INTO bank_statement_import_lines (
                id, organization_id, statement_import_id, line_number,
                external_id, bank_transaction_id, row_hash, status
            ) VALUES ($1, $2, $3, 2, $4, $5, $6, 'IMPORTED')
            """,
            f"ap-reconciliation-concurrency-line-{key}-{suffix}",
            fixture["organization_id"],
            import_id,
            external_id,
            transaction_id,
            row_hash,
        )
        await transaction.commit()
    except Exception:
        await transaction.rollback()
        raise
    return transaction_id


async def _wait_for_postgres_lock_waits(
    conn: asyncpg.Connection,
    backend_pids: list[int],
) -> None:
    deadline = asyncio.get_running_loop().time() + 8
    expected = set(backend_pids)
    while asyncio.get_running_loop().time() < deadline:
        rows = await conn.fetch(
            """
            SELECT pid
            FROM pg_stat_activity
            WHERE pid = ANY($1::int[])
              AND wait_event_type = 'Lock'
            """,
            backend_pids,
        )
        waiting = {row["pid"] for row in rows}
        if waiting == expected:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(
        f"PostgreSQL sessions did not all reach a row-lock wait: expected={sorted(expected)}"
    )


async def _cleanup_supplier_reconciliation_concurrency_fixture(
    conn: asyncpg.Connection,
    fixture: dict,
) -> None:
    organization_id = fixture["organization_id"]
    await conn.execute("SET session_replication_role = replica")
    try:
        for table in (
            "audit_logs",
            "supplier_payment_bank_reconciliation_events",
            "bank_statement_import_lines",
            "bank_transactions",
            "bank_statement_imports",
            "supplier_payment_reversals",
            "supplier_payment_allocations",
            "supplier_payments",
            "treasury_bank_accounts",
            "accounts",
            "suppliers",
            "organization_memberships",
        ):
            await conn.execute(
                f"DELETE FROM {table} WHERE organization_id = $1",
                organization_id,
            )
        await conn.execute(
            "DELETE FROM users WHERE id = ANY($1::text[])",
            [fixture["actor_id"], fixture["manager_id"]],
        )
        await conn.execute(
            "DELETE FROM organizations WHERE id = $1",
            organization_id,
        )
    finally:
        await conn.execute("SET session_replication_role = origin")


@pytest.mark.asyncio
async def test_concurrent_supplier_proposals_cannot_reserve_the_same_bank_debit():
    from fastapi import HTTPException

    from app.services.supplier_payment_reconciliation_service import (
        SupplierPaymentReconciliationService,
    )

    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    _require_cleanup_identity()

    suffix = uuid4().hex
    admin = await _connection(admin=True)
    fixture = None
    lock_transaction = admin.transaction()
    lock_released = False
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=os.getenv("POSTGRES_USER", "fip_user"),
            password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
            host=server,
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            database=os.getenv("POSTGRES_DB", "fip_db"),
        ),
        pool_pre_ping=True,
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    tasks = []
    backend_pids: list[int] = []
    both_lock_queries_started = asyncio.Event()
    arrivals = 0

    try:
        reference_a = f"AP-CONCURRENT-A-{suffix[:10].upper()}"
        reference_b = f"AP-CONCURRENT-B-{suffix[:10].upper()}"
        fixture = await _create_supplier_reconciliation_concurrency_fixture(
            admin,
            suffix,
            [("payment-a", reference_a), ("payment-b", reference_b)],
        )
        bank_transaction_id = await _insert_supplier_reconciliation_concurrency_movement(
            admin,
            fixture,
            suffix,
            "shared-debit",
            reference_a,
        )

        await lock_transaction.start()
        await admin.fetchrow(
            """
            SELECT id FROM bank_transactions
            WHERE organization_id = $1 AND id = $2
            FOR UPDATE
            """,
            fixture["organization_id"],
            bank_transaction_id,
        )

        async def propose(payment_id: str, key: str):
            nonlocal arrivals
            async with sessions() as session:
                backend_pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                backend_pids.append(backend_pid)

                class FirstScalarBarrier:
                    def __init__(self, wrapped):
                        self._wrapped = wrapped
                        self._first = True

                    async def scalar(self, statement, *args, **kwargs):
                        nonlocal arrivals
                        if self._first:
                            self._first = False
                            arrivals += 1
                            if arrivals == 2:
                                both_lock_queries_started.set()
                            await asyncio.wait_for(both_lock_queries_started.wait(), timeout=5)
                        return await self._wrapped.scalar(statement, *args, **kwargs)

                    def __getattr__(self, name):
                        return getattr(self._wrapped, name)

                service = SupplierPaymentReconciliationService(FirstScalarBarrier(session))
                response = await service.propose(
                    fixture["organization_id"],
                    fixture["actor_id"],
                    payment_id,
                    bank_transaction_id,
                    key,
                )
                return response, backend_pid

        tasks = [
            asyncio.create_task(
                propose(fixture["payment_ids"]["payment-a"], f"proposal-a-{suffix}")
            ),
            asyncio.create_task(
                propose(fixture["payment_ids"]["payment-b"], f"proposal-b-{suffix}")
            ),
        ]
        await asyncio.wait_for(both_lock_queries_started.wait(), timeout=5)
        await _wait_for_postgres_lock_waits(admin, backend_pids)
        await lock_transaction.commit()
        lock_released = True

        outcomes = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=10,
        )
        successes = [outcome for outcome in outcomes if not isinstance(outcome, BaseException)]
        failures = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        assert len(successes) == 1
        assert len(failures) == 1
        assert isinstance(failures[0], HTTPException)
        assert failures[0].status_code == 409
        assert len(set(backend_pids)) == 2
        winner, _ = successes[0]
        assert winner["event_type"] == "PROPOSED"
        assert winner["event_sequence"] == 1

        events = await admin.fetch(
            """
            SELECT bank_transaction_id, supplier_payment_id, event_type
            FROM supplier_payment_bank_reconciliation_events
            WHERE organization_id = $1
            """,
            fixture["organization_id"],
        )
        assert len(events) == 1
        assert events[0]["bank_transaction_id"] == bank_transaction_id
        assert events[0]["supplier_payment_id"] in set(fixture["payment_ids"].values())
        assert events[0]["event_type"] == "PROPOSED"
        assert await admin.fetchval(
            """
            SELECT count(*) FROM audit_logs
            WHERE organization_id = $1
              AND action = 'SUPPLIER_PAYMENT_BANK_MATCH_PROPOSED'
            """,
            fixture["organization_id"],
        ) == 1
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not lock_released:
            try:
                await lock_transaction.rollback()
            except Exception:
                pass
        await engine.dispose()
        if fixture is not None:
            try:
                await _cleanup_supplier_reconciliation_concurrency_fixture(admin, fixture)
            finally:
                await admin.close()
        else:
            await admin.close()


@pytest.mark.asyncio
async def test_concurrent_supplier_payment_cannot_be_proposed_against_a_second_debit():
    from fastapi import HTTPException

    from app.services.supplier_payment_reconciliation_service import (
        SupplierPaymentReconciliationService,
    )

    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    _require_cleanup_identity()

    suffix = uuid4().hex
    admin = await _connection(admin=True)
    fixture = None
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=os.getenv("POSTGRES_USER", "fip_user"),
            password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
            host=server,
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            database=os.getenv("POSTGRES_DB", "fip_db"),
        ),
        pool_pre_ping=True,
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    first_task = None
    second_task = None
    release_first_proposal = asyncio.Event()
    first_preview_completed = asyncio.Event()
    second_payment_lock_started = asyncio.Event()
    second_backend_pid: int | None = None

    try:
        payment_reference = f"AP-CONCURRENT-SINGLE-{suffix[:10].upper()}"
        fixture = await _create_supplier_reconciliation_concurrency_fixture(
            admin,
            suffix,
            [("single", payment_reference)],
        )
        first_bank_transaction_id = await _insert_supplier_reconciliation_concurrency_movement(
            admin,
            fixture,
            suffix,
            "first-debit",
            payment_reference,
        )

        async def first_proposal():
            async with sessions() as session:
                backend_pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
                service = SupplierPaymentReconciliationService(session)
                original_preview = service.preview_service.preview

                async def pause_after_real_preview(*args, **kwargs):
                    preview = await original_preview(*args, **kwargs)
                    assert preview.status == "CANDIDATE_FOUND"
                    first_preview_completed.set()
                    await asyncio.wait_for(release_first_proposal.wait(), timeout=10)
                    return preview

                service.preview_service.preview = pause_after_real_preview
                response = await service.propose(
                    fixture["organization_id"],
                    fixture["actor_id"],
                    fixture["payment_ids"]["single"],
                    first_bank_transaction_id,
                    f"first-proposal-{suffix}",
                )
                return response, backend_pid

        first_task = asyncio.create_task(first_proposal())
        await asyncio.wait_for(first_preview_completed.wait(), timeout=8)

        second_bank_transaction_id = await _insert_supplier_reconciliation_concurrency_movement(
            admin,
            fixture,
            suffix,
            "second-debit",
            f"OTHER-REFERENCE-{suffix[:10].upper()}",
        )

        async def second_proposal():
            nonlocal second_backend_pid
            async with sessions() as session:
                second_backend_pid = (
                    await session.execute(text("SELECT pg_backend_pid()"))
                ).scalar_one()

                class PaymentLockObserver:
                    def __init__(self, wrapped):
                        self._wrapped = wrapped
                        self._scalar_calls = 0

                    async def scalar(self, statement, *args, **kwargs):
                        self._scalar_calls += 1
                        if self._scalar_calls == 2:
                            second_payment_lock_started.set()
                        return await self._wrapped.scalar(statement, *args, **kwargs)

                    def __getattr__(self, name):
                        return getattr(self._wrapped, name)

                service = SupplierPaymentReconciliationService(PaymentLockObserver(session))
                response = await service.propose(
                    fixture["organization_id"],
                    fixture["actor_id"],
                    fixture["payment_ids"]["single"],
                    second_bank_transaction_id,
                    f"second-proposal-{suffix}",
                )
                return response, second_backend_pid

        second_task = asyncio.create_task(second_proposal())
        await asyncio.wait_for(second_payment_lock_started.wait(), timeout=5)
        await _wait_for_postgres_lock_waits(admin, [second_backend_pid])
        release_first_proposal.set()

        first_response, first_backend_pid = await asyncio.wait_for(first_task, timeout=10)
        second_outcome = await asyncio.wait_for(
            asyncio.gather(second_task, return_exceptions=True),
            timeout=10,
        )
        assert first_backend_pid != second_backend_pid
        assert first_response["event_type"] == "PROPOSED"
        assert first_response["bank_transaction_id"] == first_bank_transaction_id
        assert len(second_outcome) == 1
        assert isinstance(second_outcome[0], HTTPException)
        assert second_outcome[0].status_code == 409

        events = await admin.fetch(
            """
            SELECT bank_transaction_id, supplier_payment_id, event_type
            FROM supplier_payment_bank_reconciliation_events
            WHERE organization_id = $1
            """,
            fixture["organization_id"],
        )
        assert len(events) == 1
        assert events[0]["bank_transaction_id"] == first_bank_transaction_id
        assert events[0]["supplier_payment_id"] == fixture["payment_ids"]["single"]
        assert events[0]["event_type"] == "PROPOSED"
        assert await admin.fetchval(
            """
            SELECT count(*) FROM audit_logs
            WHERE organization_id = $1
              AND action = 'SUPPLIER_PAYMENT_BANK_MATCH_PROPOSED'
            """,
            fixture["organization_id"],
        ) == 1
    finally:
        release_first_proposal.set()
        for task in (first_task, second_task):
            if task is not None and not task.done():
                task.cancel()
        pending = [task for task in (first_task, second_task) if task is not None]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await engine.dispose()
        if fixture is not None:
            try:
                await _cleanup_supplier_reconciliation_concurrency_fixture(admin, fixture)
            finally:
                await admin.close()
        else:
            await admin.close()


async def _create_supplier_ledger_link_fixture(session, suffix: str) -> dict:
    from datetime import date
    from hashlib import sha256
    from sqlalchemy import text

    organization_id = f"ap-ledger-link-org-{suffix}"
    actor_id = f"ap-ledger-link-accountant-{suffix}"
    manager_id = f"ap-ledger-link-manager-{suffix}"
    reviewer_id = f"ap-ledger-link-reviewer-{suffix}"
    requester_id = f"ap-ledger-link-requester-{suffix}"
    supplier_id = f"ap-ledger-link-supplier-{suffix}"
    bank_account_id = f"ap-ledger-link-bank-{suffix}"
    bank_ledger_account_id = f"ap-ledger-link-bank-ledger-{suffix}"
    payment_id = f"ap-ledger-link-payment-{suffix}"
    payment_reference = f"AP-LINK-{suffix[:12].upper()}"
    import_id = f"ap-ledger-link-import-{suffix}"
    transaction_id = f"ap-ledger-link-transaction-{suffix}"
    external_id = f"AP-LINK-EXT-{suffix[:12].upper()}"
    payment_date = date(2026, 11, 20)
    source_content = f"temporary retained statement bytes {suffix}".encode("utf-8")
    content_hash = sha256(source_content).hexdigest()
    row_hash = sha256(f"temporary canonical bank row {suffix}".encode("utf-8")).hexdigest()

    await session.execute(
        text("INSERT INTO organizations (id, name, is_active, functional_currency_code) VALUES (:id, :name, TRUE, 'XAF')"),
        {"id": organization_id, "name": organization_id},
    )
    await session.execute(
        text(
            """
            INSERT INTO users (id, email, full_name, hashed_password, is_active, is_superuser)
            VALUES
                (:actor_id, :actor_email, 'AP ledger-link accountant', 'integration-only', TRUE, FALSE),
                (:manager_id, :manager_email, 'AP ledger-link manager', 'integration-only', TRUE, FALSE),
                (:reviewer_id, :reviewer_email, 'AP ledger-link second manager', 'integration-only', TRUE, FALSE),
                (:requester_id, :requester_email, 'AP ledger-link reversal requester', 'integration-only', TRUE, FALSE)
            """
        ),
        {
            "actor_id": actor_id,
            "actor_email": f"{actor_id}@example.invalid",
            "manager_id": manager_id,
            "manager_email": f"{manager_id}@example.invalid",
            "reviewer_id": reviewer_id,
            "reviewer_email": f"{reviewer_id}@example.invalid",
            "requester_id": requester_id,
            "requester_email": f"{requester_id}@example.invalid",
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO organization_memberships (id, user_id, organization_id, role, is_active)
            VALUES
                (:accountant_membership, :actor_id, :organization_id, 'ACCOUNTANT', TRUE),
                (:manager_membership, :manager_id, :organization_id, 'MANAGER', TRUE),
                (:reviewer_membership, :reviewer_id, :organization_id, 'MANAGER', TRUE),
                (:requester_membership, :requester_id, :organization_id, 'ACCOUNTANT', TRUE)
            """
        ),
        {
            "accountant_membership": f"ap-ledger-link-membership-a-{suffix}",
            "manager_membership": f"ap-ledger-link-membership-m-{suffix}",
            "reviewer_membership": f"ap-ledger-link-membership-r-{suffix}",
            "requester_membership": f"ap-ledger-link-membership-requester-{suffix}",
            "actor_id": actor_id,
            "manager_id": manager_id,
            "reviewer_id": reviewer_id,
            "requester_id": requester_id,
            "organization_id": organization_id,
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO suppliers (
                id, organization_id, code, legal_name, is_active, created_by, updated_by
            ) VALUES (
                :id, :organization_id, :code, 'Temporary supplier ledger-link fixture',
                TRUE, :actor_id, :actor_id
            )
            """
        ),
        {
            "id": supplier_id,
            "organization_id": organization_id,
            "code": f"SL{suffix[:10].upper()}",
            "actor_id": actor_id,
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO accounts (
                id, organization_id, code, name, is_active, account_type, level, path
            ) VALUES (
                :id, :organization_id, :code, 'Temporary mapped bank ledger account',
                TRUE, 'ASSET', 1, '/TEST/AP-LEDGER-LINK/BANK/'
            )
            """
        ),
        {
            "id": bank_ledger_account_id,
            "organization_id": organization_id,
            "code": f"BL{suffix[:10].upper()}",
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO treasury_bank_accounts (
                id, organization_id, ledger_account_id, bank_name, account_name,
                currency_code, is_active, created_by
            ) VALUES (
                :id, :organization_id, :ledger_account_id, 'Integration bank',
                'Temporary AP ledger-link account', 'XAF', TRUE, :actor_id
            )
            """
        ),
        {
            "id": bank_account_id,
            "organization_id": organization_id,
            "ledger_account_id": bank_ledger_account_id,
            "actor_id": actor_id,
        },
    )
    invoice_id = f"ap-ledger-link-invoice-{suffix}"
    payable_account_id = f"ap-ledger-link-payable-{suffix}"
    expense_account_id = f"ap-ledger-link-expense-{suffix}"
    coding_id = f"ap-ledger-link-coding-{suffix}"
    await session.execute(
        text(
            """
            INSERT INTO supplier_invoices (
                id, organization_id, supplier_id, invoice_number, invoice_date, due_date,
                currency_code, subtotal, tax_amount, total_amount, status,
                created_by, updated_by, approved_by, approved_at
            ) VALUES (
                :id, :organization_id, :supplier_id, :invoice_number, :invoice_date,
                :due_date, 'XAF', 100.00, 0.00, 100.00, 'DRAFT',
                :actor_id, :actor_id, NULL, NULL
            )
            """
        ),
        {
            "id": invoice_id,
            "organization_id": organization_id,
            "supplier_id": supplier_id,
            "invoice_number": f"INV-{suffix[:16].upper()}",
            "invoice_date": payment_date,
            "due_date": payment_date,
            "actor_id": actor_id,
            "manager_id": manager_id,
        },
    )
    await session.execute(
        text(
            """
            UPDATE supplier_invoices
               SET status = 'APPROVED', approved_by = :manager_id, approved_at = NOW(),
                   updated_by = :manager_id
             WHERE organization_id = :organization_id AND id = :invoice_id
            """
        ),
        {"manager_id": manager_id, "organization_id": organization_id, "invoice_id": invoice_id},
    )
    for account_id, code, account_type in (
        (payable_account_id, f"AP{suffix[:10].upper()}", "LIABILITY"),
        (expense_account_id, f"EX{suffix[:10].upper()}", "EXPENSE"),
    ):
        await session.execute(
            text(
                """
                INSERT INTO accounts (
                    id, organization_id, code, name, is_active, account_type,
                    level, path, created_at, updated_at
                ) VALUES (
                    :id, :organization_id, :code, :code, TRUE, :account_type,
                    1, :path, NOW(), NOW()
                )
                """
            ),
            {
                "id": account_id,
                "organization_id": organization_id,
                "code": code,
                "account_type": account_type,
                "path": f"/TEST/AP-LEDGER-LINK/{code}/",
            },
        )
    await session.execute(
        text(
            """
            INSERT INTO supplier_invoice_accounting_codings (
                id, created_at, updated_at, organization_id, invoice_id, version,
                currency_code_snapshot, subtotal_snapshot, tax_amount_snapshot,
                total_amount_snapshot, payable_account_id, tax_component_account_id,
                status, idempotency_key, request_hash, created_by, decided_by, decided_at
            ) VALUES (
                :id, NOW(), NOW(), :organization_id, :invoice_id, 1,
                'XAF', 100.00, 0.00, 100.00, :payable_account_id, NULL,
                'DRAFT', :idempotency_key, :request_hash, :requester_id, NULL, NULL
            )
            """
        ),
        {
            "id": coding_id,
            "organization_id": organization_id,
            "invoice_id": invoice_id,
            "payable_account_id": payable_account_id,
            "idempotency_key": f"ap-ledger-link-coding-{suffix}",
            "request_hash": sha256(f"ap-ledger-link-coding-{suffix}".encode()).hexdigest(),
            "requester_id": requester_id,
            "manager_id": manager_id,
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO supplier_invoice_accounting_coding_lines (
                id, created_at, updated_at, organization_id, coding_id,
                line_number, account_id, amount, description
            ) VALUES (
                :id, NOW(), NOW(), :organization_id, :coding_id,
                1, :account_id, 100.00, 'Integration fixture expense allocation'
            )
            """
        ),
        {
            "id": f"ap-ledger-link-coding-line-{suffix}",
            "organization_id": organization_id,
            "coding_id": coding_id,
            "account_id": expense_account_id,
        },
    )
    await session.execute(
        text(
            """
            UPDATE supplier_invoice_accounting_codings
               SET status = 'APPROVED', decided_by = :reviewer_id, decided_at = NOW()
             WHERE organization_id = :organization_id AND id = :coding_id
            """
        ),
        {"reviewer_id": reviewer_id, "organization_id": organization_id, "coding_id": coding_id},
    )
    await session.execute(
        text(
            """
            INSERT INTO supplier_payments (
                id, organization_id, supplier_id, payment_reference, payment_date,
                currency_code, amount, payment_method, idempotency_key, created_by
            ) VALUES (
                :id, :organization_id, :supplier_id, :payment_reference, :payment_date,
                'XAF', 100.00, 'BANK_TRANSFER', :idempotency_key, :actor_id
            )
            """
        ),
        {
            "id": payment_id,
            "organization_id": organization_id,
            "supplier_id": supplier_id,
            "payment_reference": payment_reference,
            "payment_date": payment_date,
            "idempotency_key": f"ap-ledger-link-payment-key-{suffix}",
            "actor_id": actor_id,
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO supplier_payment_allocations (
                id, organization_id, payment_id, invoice_id, supplier_id,
                amount, idempotency_key, created_by
            ) VALUES (
                :id, :organization_id, :payment_id, :invoice_id, :supplier_id,
                100.00, :idempotency_key, :actor_id
            )
            """
        ),
        {
            "id": f"ap-ledger-link-allocation-{suffix}",
            "organization_id": organization_id,
            "payment_id": payment_id,
            "invoice_id": invoice_id,
            "supplier_id": supplier_id,
            "idempotency_key": f"ap-ledger-link-allocation-key-{suffix}",
            "actor_id": actor_id,
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO bank_statement_imports (
                id, organization_id, treasury_bank_account_id, imported_by_user_id,
                idempotency_key, content_hash, source_filename, source_content,
                source_size_bytes, format_version, row_count, imported_count,
                duplicate_count, status
            ) VALUES (
                :id, :organization_id, :bank_account_id, :actor_id, :idempotency_key,
                :content_hash, 'temporary-ap-statement.csv', :source_content,
                :source_size_bytes, 'CSV_V1', 1, 1, 0, 'COMPLETED'
            )
            """
        ),
        {
            "id": import_id,
            "organization_id": organization_id,
            "bank_account_id": bank_account_id,
            "actor_id": actor_id,
            "idempotency_key": f"ap-ledger-link-import-key-{suffix}",
            "content_hash": content_hash,
            "source_content": source_content,
            "source_size_bytes": len(source_content),
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO bank_transactions (
                id, organization_id, treasury_bank_account_id, source_import_id,
                transaction_date, value_date, amount, description, reference,
                external_id, row_hash
            ) VALUES (
                :id, :organization_id, :bank_account_id, :import_id,
                :transaction_date, NULL, -100.00, 'Temporary supplier payment debit',
                :reference, :external_id, :row_hash
            )
            """
        ),
        {
            "id": transaction_id,
            "organization_id": organization_id,
            "bank_account_id": bank_account_id,
            "import_id": import_id,
            "transaction_date": payment_date,
            "reference": payment_reference,
            "external_id": external_id,
            "row_hash": row_hash,
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO bank_statement_import_lines (
                id, organization_id, statement_import_id, line_number,
                external_id, bank_transaction_id, row_hash, status
            ) VALUES (
                :id, :organization_id, :import_id, 2,
                :external_id, :transaction_id, :row_hash, 'IMPORTED'
            )
            """
        ),
        {
            "id": f"ap-ledger-link-line-{suffix}",
            "organization_id": organization_id,
            "import_id": import_id,
            "external_id": external_id,
            "transaction_id": transaction_id,
            "row_hash": row_hash,
        },
    )

    return {
        "organization_id": organization_id,
        "actor_id": actor_id,
        "manager_id": manager_id,
        "reviewer_id": reviewer_id,
        "requester_id": requester_id,
        "supplier_id": supplier_id,
        "bank_account_id": bank_account_id,
        "bank_ledger_account_id": bank_ledger_account_id,
        "payable_account_id": payable_account_id,
        "payment_id": payment_id,
        "payment_reference": payment_reference,
        "bank_transaction_id": transaction_id,
        "payment_date": payment_date,
    }


async def _create_supplier_ledger_link_journal_entry(
    session,
    fixture: dict,
    suffix: str,
    *,
    amount=None,
    bank_credit: bool = True,
    post: bool = True,
):
    from decimal import Decimal

    from app.schemas.accounting.journal_entry import JournalEntryCreate, JournalEntryLineCreate
    from app.services.accounting.journal_entry_service import JournalEntryService

    amount = Decimal("100.00") if amount is None else Decimal(amount)
    fiscal_year_id = f"ap-ledger-link-year-{fixture['organization_id']}"
    fiscal_period_id = f"ap-ledger-link-period-{fixture['organization_id']}"
    counterpart_account_id = fixture["payable_account_id"]

    from sqlalchemy import text

    existing_year = await session.scalar(
        text("SELECT id FROM fiscal_years WHERE organization_id = :org AND id = :id"),
        {"org": fixture["organization_id"], "id": fiscal_year_id},
    )
    if existing_year is None:
        await session.execute(
            text(
                """
                INSERT INTO fiscal_years (
                    id, name, start_date, end_date, organization_id, status, created_at, updated_at
                ) VALUES (
                    :id, 'FY-2026', '2026-01-01', '2026-12-31', :org, 'OPEN', NOW(), NOW()
                )
                """
            ),
            {"id": fiscal_year_id, "org": fixture["organization_id"]},
        )
    existing_period = await session.scalar(
        text("SELECT id FROM fiscal_periods WHERE organization_id = :org AND id = :id"),
        {"org": fixture["organization_id"], "id": fiscal_period_id},
    )
    if existing_period is None:
        await session.execute(
            text(
                """
                INSERT INTO fiscal_periods (
                    id, name, start_date, end_date, status, fiscal_year_id,
                    organization_id, created_at, updated_at
                ) VALUES (
                    :id, 'November-2026', '2026-11-01', '2026-11-30', 'OPEN',
                    :year_id, :org, NOW(), NOW()
                )
                """
            ),
            {
                "id": fiscal_period_id,
                "year_id": fiscal_year_id,
                "org": fixture["organization_id"],
            },
        )
    if bank_credit:
        lines = [
            JournalEntryLineCreate(
                account_id=counterpart_account_id,
                debit=amount,
                credit=Decimal("0.00"),
            ),
            JournalEntryLineCreate(
                account_id=fixture["bank_ledger_account_id"],
                debit=Decimal("0.00"),
                credit=amount,
            ),
        ]
    else:
        lines = [
            JournalEntryLineCreate(
                account_id=fixture["bank_ledger_account_id"],
                debit=amount,
                credit=Decimal("0.00"),
            ),
            JournalEntryLineCreate(
                account_id=counterpart_account_id,
                debit=Decimal("0.00"),
                credit=amount,
            ),
        ]

    journal_service = JournalEntryService(session)
    entry = await journal_service.create(
        fixture["organization_id"],
        fixture["actor_id"],
        JournalEntryCreate(
            fiscal_period_id=fiscal_period_id,
            entry_date=fixture["payment_date"],
            reference=f"AP-LINK-{suffix[-12:].upper()}",
            description=f"Temporary supplier payment ledger-link fixture {suffix}",
            idempotency_key=f"ap-ledger-link-journal-{suffix}",
            lines=lines,
        ),
    )
    if not post:
        return entry.id
    await journal_service.post(
        fixture["organization_id"],
        entry.id,
        fixture["manager_id"],
    )
    return entry.id


async def _approve_supplier_journal_reversal(
    session,
    fixture: dict,
    journal_entry_id: str,
    idempotency_key: str,
):
    from app.schemas.accounting.journal_entry import (
        JournalEntryReverse,
        JournalEntryReversalDecision,
    )
    from app.services.accounting.journal_entry_service import JournalEntryService

    service = JournalEntryService(session)
    request = await service.request_reversal(
        fixture["organization_id"],
        journal_entry_id,
        fixture["requester_id"],
        "Integration-only request to correct the supplier payment journal",
    )
    decision = await service.decide_reversal(
        fixture["organization_id"],
        journal_entry_id,
        request.request_id,
        fixture["reviewer_id"],
        JournalEntryReversalDecision(
            approve=True,
            reason="Integration-only independent approval of the supplier journal correction",
            reversal=JournalEntryReverse(
                idempotency_key=idempotency_key,
                description="Integration-only approved supplier journal reversal",
            ),
        ),
    )
    return decision["reversal"]


async def _propose_and_confirm_supplier_payment_reconciliation(session, fixture: dict, suffix: str):
    from app.services.supplier_payment_reconciliation_service import (
        SupplierPaymentReconciliationService,
    )

    service = SupplierPaymentReconciliationService(session)
    proposal = await service.propose(
        fixture["organization_id"],
        fixture["actor_id"],
        fixture["payment_id"],
        fixture["bank_transaction_id"],
        f"ap-ledger-link-proposal-{suffix}",
    )
    confirmation = await service.confirm(
        fixture["organization_id"],
        fixture["manager_id"],
        fixture["payment_id"],
        fixture["bank_transaction_id"],
        proposal["id"],
        f"ap-ledger-link-confirm-{suffix}",
    )
    return confirmation


@pytest.mark.asyncio
async def test_supplier_payment_ledger_link_is_idempotent_append_only_and_requires_journal_reversal():
    from fastapi import HTTPException
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    from app.repositories.audit.audit_log_repository import AuditLogRepository
    from app.services.supplier_payment_ledger_link_service import SupplierPaymentLedgerLinkService
    from app.services.supplier_payment_reconciliation_service import SupplierPaymentReconciliationService

    async with _supplier_bank_preview_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        fixture = await _create_supplier_ledger_link_fixture(session, suffix)
        confirmation = await _propose_and_confirm_supplier_payment_reconciliation(session, fixture, suffix)
        journal_entry_id = await _create_supplier_ledger_link_journal_entry(
            session, fixture, f"{suffix}-first", bank_credit=True
        )
        service = SupplierPaymentLedgerLinkService(session)

        link = await service.link_posted_entry(
            fixture["organization_id"],
            fixture["actor_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["id"],
            journal_entry_id,
            f"ap-ledger-link-{suffix}-1",
        )
        repeated = await service.link_posted_entry(
            fixture["organization_id"],
            fixture["actor_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["id"],
            journal_entry_id,
            f"ap-ledger-link-{suffix}-1",
        )
        assert link["journal_entry_status"] == "POSTED"
        assert link["link_sequence"] == 1
        assert repeated["id"] == link["id"]
        assert link["evidence"]["verification"]["source_sha256_verified"] is True
        assert link["evidence"]["verification"]["journal_lines_match_ledger_postings"] is True
        assert link["evidence"]["verification"]["supplier_payable_debits_match_approved_allocations"] is True

        with pytest.raises(HTTPException) as same_confirmer_error:
            await service.link_posted_entry(
                fixture["organization_id"],
                fixture["manager_id"],
                fixture["payment_id"],
                fixture["bank_transaction_id"],
                confirmation["id"],
                journal_entry_id,
                f"ap-ledger-link-same-confirmer-{suffix}",
            )
        assert same_confirmer_error.value.status_code == 403

        reconciliation_service = SupplierPaymentReconciliationService(session)
        with pytest.raises(HTTPException) as premature_reversal:
            await reconciliation_service.reverse(
                fixture["organization_id"],
                fixture["reviewer_id"],
                fixture["payment_id"],
                fixture["bank_transaction_id"],
                confirmation["id"],
                f"ap-ledger-link-premature-reversal-{suffix}",
                "Linked journal entry is still posted",
            )
        assert premature_reversal.value.status_code == 409

        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "UPDATE supplier_payment_bank_reconciliation_ledger_links "
                        "SET idempotency_key = 'tampered' WHERE id = :link_id"
                    ),
                    {"link_id": link["id"]},
                )
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "DELETE FROM supplier_payment_bank_reconciliation_ledger_links "
                        "WHERE id = :link_id"
                    ),
                    {"link_id": link["id"]},
                )
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(text("TRUNCATE supplier_payment_bank_reconciliation_ledger_links"))

        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        """
                        INSERT INTO supplier_payment_bank_reconciliation_events (
                            id, organization_id, bank_transaction_id, supplier_payment_id,
                            event_sequence, event_type, previous_event_id, actor_id,
                            idempotency_key, occurred_at, reason, matching_basis, evidence_json
                        ) VALUES (
                            :id, :org, :transaction_id, :payment_id, 3, 'REVERSED',
                            :confirmation_id, :actor_id, :key, NOW(),
                            'direct SQL reversal attempt', NULL, NULL
                        )
                        """
                    ),
                    {
                        "id": f"ap-ledger-link-direct-reversal-{suffix}",
                        "org": fixture["organization_id"],
                        "transaction_id": fixture["bank_transaction_id"],
                        "payment_id": fixture["payment_id"],
                        "confirmation_id": confirmation["id"],
                        "actor_id": fixture["reviewer_id"],
                        "key": f"ap-ledger-link-direct-reversal-key-{suffix}",
                    },
                )

        await _approve_supplier_journal_reversal(
            session,
            fixture,
            journal_entry_id,
            f"ap-ledger-link-reverse-journal-{suffix}-1",
        )
        replacement_entry_id = await _create_supplier_ledger_link_journal_entry(
            session, fixture, f"{suffix}-replacement", bank_credit=True
        )
        replacement = await service.link_posted_entry(
            fixture["organization_id"],
            fixture["actor_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["id"],
            replacement_entry_id,
            f"ap-ledger-link-{suffix}-2",
        )
        assert replacement["link_sequence"] == 2
        assert replacement["previous_link_id"] == link["id"]

        with pytest.raises(HTTPException) as second_premature_reversal:
            await reconciliation_service.reverse(
                fixture["organization_id"],
                fixture["reviewer_id"],
                fixture["payment_id"],
                fixture["bank_transaction_id"],
                confirmation["id"],
                f"ap-ledger-link-premature-reversal-2-{suffix}",
                "Replacement journal entry is still posted",
            )
        assert second_premature_reversal.value.status_code == 409

        await _approve_supplier_journal_reversal(
            session,
            fixture,
            replacement_entry_id,
            f"ap-ledger-link-reverse-journal-{suffix}-2",
        )
        reversed_event = await reconciliation_service.reverse(
            fixture["organization_id"],
            fixture["reviewer_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["id"],
            f"ap-ledger-link-reconciliation-reversal-{suffix}",
            "Both linked journal entries were reversed",
        )
        assert reversed_event["event_type"] == "REVERSED"

        history = await service.list_links(
            fixture["organization_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["id"],
        )
        assert [item["link_sequence"] for item in history] == [1, 2]
        assert [item["journal_entry_status"] for item in history] == ["REVERSED", "REVERSED"]

        audit_valid, audit_count = await AuditLogRepository(session).inspect_organization_chain(
            fixture["organization_id"]
        )
        assert audit_valid is True
        assert audit_count >= 8


@pytest.mark.asyncio
async def test_supplier_payment_ledger_link_rejects_draft_wrong_direction_and_amount_mismatch():
    from fastapi import HTTPException

    from app.services.supplier_payment_ledger_link_service import SupplierPaymentLedgerLinkService

    async with _supplier_bank_preview_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        fixture = await _create_supplier_ledger_link_fixture(session, suffix)
        confirmation = await _propose_and_confirm_supplier_payment_reconciliation(session, fixture, suffix)
        service = SupplierPaymentLedgerLinkService(session)

        draft_entry_id = await _create_supplier_ledger_link_journal_entry(
            session, fixture, f"{suffix}-draft", bank_credit=True, post=False
        )
        with pytest.raises(HTTPException) as draft_error:
            await service.link_posted_entry(
                fixture["organization_id"],
                fixture["actor_id"],
                fixture["payment_id"],
                fixture["bank_transaction_id"],
                confirmation["id"],
                draft_entry_id,
                f"ap-ledger-link-draft-{suffix}",
            )
        assert draft_error.value.status_code == 409

        wrong_direction_entry_id = await _create_supplier_ledger_link_journal_entry(
            session, fixture, f"{suffix}-wrong-direction", bank_credit=False
        )
        with pytest.raises(HTTPException) as direction_error:
            await service.link_posted_entry(
                fixture["organization_id"],
                fixture["actor_id"],
                fixture["payment_id"],
                fixture["bank_transaction_id"],
                confirmation["id"],
                wrong_direction_entry_id,
                f"ap-ledger-link-wrong-direction-{suffix}",
            )
        assert direction_error.value.status_code == 409

        wrong_amount_entry_id = await _create_supplier_ledger_link_journal_entry(
            session,
            fixture,
            f"{suffix}-wrong-amount",
            amount="99.00",
            bank_credit=True,
        )
        with pytest.raises(HTTPException) as amount_error:
            await service.link_posted_entry(
                fixture["organization_id"],
                fixture["actor_id"],
                fixture["payment_id"],
                fixture["bank_transaction_id"],
                confirmation["id"],
                wrong_amount_entry_id,
                f"ap-ledger-link-wrong-amount-{suffix}",
            )
        assert amount_error.value.status_code == 409

        from sqlalchemy import func, select

        from app.models.supplier_payment_bank_reconciliation_ledger_link import (
            SupplierPaymentBankReconciliationLedgerLink,
        )

        assert await session.scalar(
            select(func.count(SupplierPaymentBankReconciliationLedgerLink.id)).where(
                SupplierPaymentBankReconciliationLedgerLink.organization_id == fixture["organization_id"]
            )
        ) == 0

@pytest.mark.asyncio
async def test_supplier_payment_reconciliation_status_tracks_latest_event_and_ledger_link():
    from app.repositories.audit.audit_log_repository import AuditLogRepository
    from app.services.supplier_payment_ledger_link_service import SupplierPaymentLedgerLinkService
    from app.services.supplier_payment_reconciliation_service import SupplierPaymentReconciliationService
    from app.services.supplier_payment_reconciliation_status_service import (
        SupplierPaymentReconciliationStatusService,
    )

    async with _supplier_bank_preview_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        fixture = await _create_supplier_ledger_link_fixture(session, suffix)
        status_service = SupplierPaymentReconciliationStatusService(session)
        reconciliation_service = SupplierPaymentReconciliationService(session)

        unmatched = await status_service.get_status(
            fixture["organization_id"], fixture["payment_id"]
        )
        assert unmatched["status"] == "UNMATCHED"
        assert unmatched["latest_event"] is None
        assert unmatched["bank_transaction"] is None
        assert unmatched["latest_ledger_link"] is None

        cash_payment_id = f"ap-ledger-link-cash-payment-{suffix}"
        await session.execute(
            text(
                """
                INSERT INTO supplier_payments (
                    id, organization_id, supplier_id, payment_reference, payment_date,
                    currency_code, amount, payment_method, idempotency_key, created_by
                ) VALUES (
                    :id, :organization_id, :supplier_id, :payment_reference, :payment_date,
                    'XAF', 25.00, 'CASH', :idempotency_key, :created_by
                )
                """
            ),
            {
                "id": cash_payment_id,
                "organization_id": fixture["organization_id"],
                "supplier_id": fixture["supplier_id"],
                "payment_reference": f"CASH-{suffix[:12].upper()}",
                "payment_date": fixture["payment_date"],
                "idempotency_key": f"cash-status-key-{suffix}",
                "created_by": fixture["actor_id"],
            },
        )
        cash_status = await status_service.get_status(
            fixture["organization_id"], cash_payment_id
        )
        assert cash_status["status"] == "NOT_APPLICABLE"
        assert cash_status["payment_method"] == "CASH"
        assert cash_status["bank_transaction"] is None

        from fastapi import HTTPException

        with pytest.raises(HTTPException) as tenant_error:
            await status_service.get_status(
                f"other-tenant-{suffix}", fixture["payment_id"]
            )
        assert tenant_error.value.status_code == 404

        first_proposal = await reconciliation_service.propose(
            fixture["organization_id"],
            fixture["actor_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            f"status-first-proposal-{suffix}",
        )
        pending = await status_service.get_status(
            fixture["organization_id"], fixture["payment_id"]
        )
        assert pending["status"] == "PROPOSAL_PENDING"
        assert pending["latest_event"]["id"] == first_proposal["id"]
        assert pending["bank_transaction"]["id"] == fixture["bank_transaction_id"]

        await reconciliation_service.reject(
            fixture["organization_id"],
            fixture["manager_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            first_proposal["id"],
            f"status-reject-proposal-{suffix}",
            "The first evidence review was rejected",
        )
        rejected = await status_service.get_status(
            fixture["organization_id"], fixture["payment_id"]
        )
        assert rejected["status"] == "REJECTED"

        second_proposal = await reconciliation_service.propose(
            fixture["organization_id"],
            fixture["actor_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            f"status-second-proposal-{suffix}",
        )
        confirmation = await reconciliation_service.confirm(
            fixture["organization_id"],
            fixture["manager_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            second_proposal["id"],
            f"status-confirm-proposal-{suffix}",
        )
        confirmed = await status_service.get_status(
            fixture["organization_id"], fixture["payment_id"]
        )
        assert confirmed["status"] == "CONFIRMED_NOT_LINKED"
        assert confirmed["latest_event"]["id"] == confirmation["id"]
        assert confirmed["latest_ledger_link"] is None

        journal_entry_id = await _create_supplier_ledger_link_journal_entry(
            session, fixture, f"{suffix}-status", bank_credit=True
        )
        link = await SupplierPaymentLedgerLinkService(session).link_posted_entry(
            fixture["organization_id"],
            fixture["actor_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["id"],
            journal_entry_id,
            f"status-ledger-link-{suffix}",
        )
        linked = await status_service.get_status(
            fixture["organization_id"], fixture["payment_id"]
        )
        assert linked["status"] == "LINKED_TO_POSTED_ENTRY"
        assert linked["latest_ledger_link"]["id"] == link["id"]
        assert linked["latest_ledger_link"]["journal_entry_status"] == "POSTED"

        audit_valid_before, audit_count_before = await AuditLogRepository(
            session
        ).inspect_organization_chain(fixture["organization_id"])
        assert audit_valid_before is True
        repeated_read = await status_service.get_status(
            fixture["organization_id"], fixture["payment_id"]
        )
        audit_valid_after, audit_count_after = await AuditLogRepository(
            session
        ).inspect_organization_chain(fixture["organization_id"])
        assert repeated_read["status"] == "LINKED_TO_POSTED_ENTRY"
        assert audit_valid_after is True
        assert audit_count_after == audit_count_before

        await _approve_supplier_journal_reversal(
            session,
            fixture,
            journal_entry_id,
            f"status-reverse-journal-{suffix}",
        )
        linked_reversed = await status_service.get_status(
            fixture["organization_id"], fixture["payment_id"]
        )
        assert linked_reversed["status"] == "LINKED_ENTRY_REVERSED"
        assert linked_reversed["latest_ledger_link"]["journal_entry_status"] == "REVERSED"

        await reconciliation_service.reverse(
            fixture["organization_id"],
            fixture["reviewer_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["id"],
            f"status-reverse-reconciliation-{suffix}",
            "The linked journal entry was reversed",
        )
        reversed_status = await status_service.get_status(
            fixture["organization_id"], fixture["payment_id"]
        )
        assert reversed_status["status"] == "REVERSED"
        assert reversed_status["latest_event"]["event_type"] == "REVERSED"
        assert reversed_status["latest_ledger_link"]["journal_entry_status"] == "REVERSED"
        assert reversed_status["payment_reversed"] is False

        audit_valid, audit_count = await AuditLogRepository(
            session
        ).inspect_organization_chain(fixture["organization_id"])
        assert audit_valid is True
        assert audit_count >= 8


@pytest.mark.asyncio
async def test_supplier_reconciliation_events_and_ledger_links_obey_closed_period_lock():
    from fastapi import HTTPException
    from sqlalchemy.exc import DBAPIError
    from app.services.supplier_payment_ledger_link_service import SupplierPaymentLedgerLinkService
    from app.services.supplier_payment_reconciliation_service import SupplierPaymentReconciliationService

    async with _supplier_bank_preview_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        fixture = await _create_supplier_ledger_link_fixture(session, suffix)
        journal_entry_id = await _create_supplier_ledger_link_journal_entry(
            session, fixture, f"{suffix}-period-lock", bank_credit=True
        )
        confirmation = await _propose_and_confirm_supplier_payment_reconciliation(
            session, fixture, suffix
        )

        from app.schemas.accounting.fiscal_period_close_run import (
            FiscalPeriodCloseRunCreate,
            FiscalPeriodCloseRunDecision,
        )
        from app.services.accounting.fiscal_period_close_run_service import (
            FiscalPeriodCloseRunService,
        )
        from app.services.accounting.fiscal_period_service import FiscalPeriodService

        owner_id = f"ap-ledger-link-owner-{suffix}"
        await session.execute(
            text(
                """
                INSERT INTO users (
                    id, email, full_name, hashed_password, is_active, is_superuser,
                    created_at, updated_at
                ) VALUES (
                    :id, :email, 'AP period closer', 'integration-only', TRUE, FALSE,
                    NOW(), NOW()
                )
                """
            ),
            {"id": owner_id, "email": f"{owner_id}@example.invalid"},
        )
        await session.execute(
            text(
                """
                INSERT INTO organization_memberships (
                    id, user_id, organization_id, role, is_active, created_at, updated_at
                ) VALUES (:id, :user_id, :organization_id, 'OWNER', TRUE, NOW(), NOW())
                """
            ),
            {
                "id": f"ap-ledger-link-owner-membership-{suffix}",
                "user_id": owner_id,
                "organization_id": fixture["organization_id"],
            },
        )

        reconciliation_service = SupplierPaymentReconciliationService(session)
        link_service = SupplierPaymentLedgerLinkService(session)
        link = await link_service.link_posted_entry(
            fixture["organization_id"],
            fixture["actor_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["id"],
            journal_entry_id,
            f"ap-ledger-link-period-lock-{suffix}",
        )

        close_service = FiscalPeriodCloseRunService(session)
        period_id = f"ap-ledger-link-period-{fixture['organization_id']}"
        close_run = await close_service.create(
            fixture["organization_id"],
            period_id,
            fixture["actor_id"],
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )
        approved = await close_service.decide(
            fixture["organization_id"],
            period_id,
            close_run.id,
            fixture["manager_id"],
            FiscalPeriodCloseRunDecision(
                request_id=uuid4(),
                approve=True,
                reason="Independent sign-off for the supplier reconciliation period-lock contract",
                acknowledge_review_items=True,
            ),
        )
        assert approved.status == "APPROVED"
        await FiscalPeriodService(session).close_period(
            fixture["organization_id"], period_id, owner_id
        )
        await session.commit()

        confirmation_retry = await reconciliation_service.confirm(
            fixture["organization_id"],
            fixture["manager_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["previous_event_id"],
            f"ap-ledger-link-confirm-{suffix}",
        )
        assert confirmation_retry["id"] == confirmation["id"]

        link_retry = await link_service.link_posted_entry(
            fixture["organization_id"],
            fixture["actor_id"],
            fixture["payment_id"],
            fixture["bank_transaction_id"],
            confirmation["id"],
            journal_entry_id,
            f"ap-ledger-link-period-lock-{suffix}",
        )
        assert link_retry["id"] == link["id"]

        with pytest.raises(HTTPException) as reversal_blocked:
            await reconciliation_service.reverse(
                fixture["organization_id"],
                fixture["reviewer_id"],
                fixture["payment_id"],
                fixture["bank_transaction_id"],
                confirmation["id"],
                f"ap-reconciliation-closed-period-reversal-{suffix}",
                "A new supplier reconciliation reversal must not alter a closed period",
            )
        assert reversal_blocked.value.status_code == 409
        assert reversal_blocked.value.detail == (
            "Financial source records can only be changed while their fiscal period is OPEN"
        )

        with pytest.raises(HTTPException) as link_blocked:
            await link_service.link_posted_entry(
                fixture["organization_id"],
                fixture["actor_id"],
                fixture["payment_id"],
                fixture["bank_transaction_id"],
                confirmation["id"],
                journal_entry_id,
                f"ap-ledger-link-closed-period-new-key-{suffix}",
            )
        assert link_blocked.value.status_code == 409
        assert link_blocked.value.detail == (
            "Financial source records can only be changed while their fiscal period is OPEN"
        )

        async def assert_period_guard(statement_sql: str, params: dict[str, object]) -> None:
            with pytest.raises(DBAPIError) as blocked:
                async with session.begin_nested():
                    await session.execute(text(statement_sql), params)
            assert getattr(blocked.value.orig, "sqlstate", None) == "23514"
            assert (
                "Financial source records can only be changed while their fiscal period is OPEN"
                in str(blocked.value.orig)
            )

        await assert_period_guard(
            """
            INSERT INTO supplier_payment_bank_reconciliation_events (
                id, organization_id, bank_transaction_id, supplier_payment_id,
                event_sequence, event_type, previous_event_id, actor_id,
                idempotency_key, occurred_at, reason, matching_basis, evidence_json
            ) VALUES (
                :id, :organization_id, :transaction_id, :payment_id,
                3, 'REVERSED', :previous_event_id, :actor_id,
                :idempotency_key, NOW(), 'Direct SQL closed-period reversal', NULL, NULL
            )
            """,
            {
                "id": f"ap-closed-period-direct-event-{suffix}",
                "organization_id": fixture["organization_id"],
                "transaction_id": fixture["bank_transaction_id"],
                "payment_id": fixture["payment_id"],
                "previous_event_id": confirmation["id"],
                "actor_id": fixture["reviewer_id"],
                "idempotency_key": f"ap-closed-period-direct-event-key-{suffix}",
            },
        )
        await assert_period_guard(
            """
            INSERT INTO supplier_payment_bank_reconciliation_ledger_links (
                id, organization_id, reconciliation_event_id, journal_entry_id,
                link_sequence, previous_link_id, actor_id, idempotency_key,
                request_hash, linked_at, evidence_json
            ) VALUES (
                :id, :organization_id, :event_id, :journal_entry_id,
                2, :previous_link_id, :actor_id, :idempotency_key,
                :request_hash, NOW(), '{}'
            )
            """,
            {
                "id": f"ap-closed-period-direct-link-{suffix}",
                "organization_id": fixture["organization_id"],
                "event_id": confirmation["id"],
                "journal_entry_id": journal_entry_id,
                "previous_link_id": link["id"],
                "actor_id": fixture["actor_id"],
                "idempotency_key": f"ap-closed-period-direct-link-key-{suffix}",
                "request_hash": "b" * 64,
            },
        )

        trigger_rows = await session.execute(
            text(
                """
                SELECT tgname
                  FROM pg_trigger
                 WHERE NOT tgisinternal
                   AND tgname IN (
                       'trg_00_supplier_payment_reconciliation_event_period_lock',
                       'trg_00_supplier_payment_reconciliation_ledger_link_period_lock'
                   )
                """
            )
        )
        assert {row[0] for row in trigger_rows} == {
            "trg_00_supplier_payment_reconciliation_event_period_lock",
            "trg_00_supplier_payment_reconciliation_ledger_link_period_lock",
        }


@pytest.mark.asyncio
async def test_concurrent_distinct_supplier_payments_cannot_overallocate_one_invoice():
    """Invoice row locking must serialize allocations from different payments."""
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")
    _require_cleanup_identity()

    database_uri = (
        f"postgresql+asyncpg://{os.getenv('POSTGRES_USER', 'fip_user')}"
        f":{os.getenv('POSTGRES_PASSWORD', 'fip_password')}@{server}"
        f":{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'fip_db')}"
    )
    engine = create_async_engine(database_uri, pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    suffix = uuid4().hex
    organization_id = f"allocation-race-org-{suffix}"
    actor_id = f"allocation-race-actor-{suffix}"
    reviewer_id = f"allocation-race-reviewer-{suffix}"
    supplier_id = f"allocation-race-supplier-{suffix}"
    invoice_id = f"allocation-race-invoice-{suffix}"
    payment_ids = [f"allocation-race-payment-{index}-{suffix}" for index in (1, 2)]
    blocker = await _connection(admin=True)
    tasks = []
    barrier = asyncio.Event()
    arrivals = 0

    try:
        await blocker.execute(
            "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
            organization_id, f"Allocation race {suffix}",
        )
        await blocker.execute(
            """
            INSERT INTO users (id, email, hashed_password, is_active, is_superuser)
            VALUES ($1, $2, 'integration-only', TRUE, FALSE),
                   ($3, $4, 'integration-only', TRUE, FALSE)
            """,
            actor_id, f"allocation-race-actor-{suffix}@example.test",
            reviewer_id, f"allocation-race-reviewer-{suffix}@example.test",
        )
        await blocker.execute(
            """
            INSERT INTO suppliers (
                id, organization_id, code, legal_name, is_active, created_by, updated_by
            ) VALUES ($1, $2, $3, 'Allocation race supplier', TRUE, $4, $4)
            """,
            supplier_id, organization_id, f"R{suffix[:12].upper()}", actor_id,
        )
        await blocker.execute(
            """
            INSERT INTO supplier_invoices (
                id, organization_id, supplier_id, invoice_number,
                invoice_date, due_date, currency_code, subtotal, tax_amount,
                total_amount, status, created_by, updated_by, approved_by, approved_at
            ) VALUES (
                $1, $2, $3, $4, DATE '2026-11-01', DATE '2026-11-30',
                'XAF', 100, 0, 100, 'APPROVED', $5, $5, $6, now()
            )
            """,
            invoice_id, organization_id, supplier_id,
            f"INV-RACE-{suffix}", actor_id, reviewer_id,
        )
        for index, payment_id in enumerate(payment_ids, start=1):
            await blocker.execute(
                """
                INSERT INTO supplier_payments (
                    id, organization_id, supplier_id, payment_reference, payment_date,
                    currency_code, amount, payment_method, idempotency_key, created_by
                ) VALUES ($1, $2, $3, $4, DATE '2026-11-20',
                          'XAF', $5, 'BANK_TRANSFER', $6, $7)
                """,
                payment_id, organization_id, supplier_id,
                f"RACE-PAY-{index}-{suffix}", "70.00" if index == 1 else "50.00",
                f"race-payment-key-{index}-{suffix}", actor_id,
            )

        async def allocate(payment_id: str, amount: str, index: int):
            nonlocal arrivals
            async with sessions() as session:
                pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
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
                            await asyncio.wait_for(barrier.wait(), timeout=10)
                        return result

                    def __getattr__(self, name):
                        return getattr(self._wrapped, name)

                service = SupplierPaymentService(FirstLookupBarrier(session))
                try:
                    allocation = await service.allocate(
                        organization_id,
                        actor_id,
                        payment_id,
                        SupplierPaymentAllocationCreate(
                            invoice_id=invoice_id,
                            amount=Decimal(amount),
                        ),
                        f"race-allocation-key-{index}-{suffix}",
                    )
                    return ("accepted", allocation.id, pid)
                except HTTPException as exc:
                    return ("rejected", exc.status_code, pid)

        tasks = [
            asyncio.create_task(allocate(payment_ids[0], "70.00", 1)),
            asyncio.create_task(allocate(payment_ids[1], "50.00", 2)),
        ]
        outcomes = await asyncio.gather(*tasks)

        assert outcomes[0][2] != outcomes[1][2], "allocations must use independent PostgreSQL backends"
        assert sorted(outcome[0] for outcome in outcomes) == ["accepted", "rejected"]
        rejected = next(outcome for outcome in outcomes if outcome[0] == "rejected")
        assert rejected[1] == 422

        persisted = await blocker.fetchrow(
            """
            SELECT count(*) AS allocation_count, COALESCE(sum(amount), 0) AS allocated
              FROM supplier_payment_allocations
             WHERE organization_id=$1 AND invoice_id=$2
            """,
            organization_id, invoice_id,
        )
        assert persisted["allocation_count"] == 1
        assert Decimal(persisted["allocated"]) <= Decimal("100.00")
        audit_count = await blocker.fetchval(
            """
            SELECT count(*) FROM audit_logs
             WHERE organization_id=$1 AND action='SUPPLIER_PAYMENT_ALLOCATED'
               AND request_id LIKE $2
            """,
            organization_id, f"race-allocation-key-%-{suffix}",
        )
        assert audit_count == 1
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
                "DELETE FROM audit_logs WHERE organization_id=$1 AND request_id LIKE $2",
                organization_id, f"race-allocation-key-%-{suffix}",
            )
            await blocker.execute(
                "DELETE FROM supplier_payment_allocations WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM supplier_payments WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM supplier_invoices WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute("DELETE FROM suppliers WHERE organization_id=$1", organization_id)
            await blocker.execute("DELETE FROM users WHERE id=ANY($1::text[])", [actor_id, reviewer_id])
            await blocker.execute("DELETE FROM organizations WHERE id=$1", organization_id)
        finally:
            await blocker.execute("SET session_replication_role = origin")
            await blocker.close()


@pytest.mark.parametrize("first_lock_owner", ["allocation", "reversal"])
@pytest.mark.asyncio
async def test_concurrent_supplier_payment_allocation_and_reversal_are_serialized(first_lock_owner: str):
    """Allocation and reversal on one payment must serialize on the payment row."""
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")
    _require_cleanup_identity()

    database_uri = URL.create(
        "postgresql+asyncpg",
        username=os.getenv("POSTGRES_USER", "fip_user"),
        password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
        host=server,
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )
    engine = create_async_engine(database_uri, pool_pre_ping=True)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    suffix = uuid4().hex
    organization_id = f"payment-allocation-reversal-org-{suffix}"
    creator_id = f"payment-allocation-reversal-creator-{suffix}"
    manager_id = f"payment-allocation-reversal-manager-{suffix}"
    supplier_id = f"payment-allocation-reversal-supplier-{suffix}"
    invoice_id = f"payment-allocation-reversal-invoice-{suffix}"
    payment_id = f"payment-allocation-reversal-payment-{suffix}"
    allocation_key = f"allocation-race-key-{suffix}"
    reversal_key = f"reversal-race-key-{suffix}"
    blocker = await _connection(admin=True)
    lock_transaction = blocker.transaction()
    lock_released = False
    tasks = []
    contender_sessions = [sessions(), sessions()]
    contender_backend_pids: set[int] = set()
    backend_pid_queue: asyncio.Queue[int] = asyncio.Queue()
    prepared_backend_pids: list[int] = []

    try:
        await blocker.execute(
            "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
            organization_id, f"Allocation reversal race {suffix}",
        )
        await blocker.execute(
            """
            INSERT INTO users (id, email, hashed_password, is_active, is_superuser)
            VALUES ($1, $2, 'integration-only', TRUE, FALSE),
                   ($3, $4, 'integration-only', TRUE, FALSE)
            """,
            creator_id, f"allocation-reversal-creator-{suffix}@example.test",
            manager_id, f"allocation-reversal-manager-{suffix}@example.test",
        )
        await blocker.execute(
            """
            INSERT INTO suppliers (
                id, organization_id, code, legal_name, is_active, created_by, updated_by
            ) VALUES ($1, $2, $3, 'Allocation reversal supplier', TRUE, $4, $4)
            """,
            supplier_id, organization_id, f"AR{suffix[:10].upper()}", creator_id,
        )
        await blocker.execute(
            """
            INSERT INTO supplier_invoices (
                id, organization_id, supplier_id, invoice_number, invoice_date,
                due_date, currency_code, subtotal, tax_amount, total_amount,
                status, created_by, updated_by, approved_by, approved_at
            ) VALUES (
                $1, $2, $3, $4, DATE '2026-11-01', DATE '2026-12-01',
                'XAF', 100, 0, 100, 'APPROVED', $5, $5, $6, now()
            )
            """,
            invoice_id, organization_id, supplier_id,
            f"AR-INV-{suffix}", creator_id, manager_id,
        )
        await blocker.execute(
            """
            INSERT INTO supplier_payments (
                id, organization_id, supplier_id, payment_reference, payment_date,
                currency_code, amount, payment_method, idempotency_key, created_by
            ) VALUES ($1, $2, $3, $4, DATE '2026-11-29', 'XAF', 100,
                      'BANK_TRANSFER', $5, $6)
            """,
            payment_id, organization_id, supplier_id, f"AR-PAY-{suffix}",
            f"payment-create-{suffix}", creator_id,
        )

        # Acquire and warm both independent SQLAlchemy/asyncpg connections before
        # introducing contention. asyncpg may perform PostgreSQL type-catalog
        # introspection on a connection's first typed query; doing that after
        # the blocker is held can make the second backend wait on catalog work
        # rather than on the supplier-payment row under test.
        for contender_session in contender_sessions:
            backend_pid = (await contender_session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            await contender_session.execute(
                text("SELECT * FROM supplier_payments WHERE organization_id=:organization_id AND id=:payment_id"),
                {"organization_id": organization_id, "payment_id": payment_id},
            )
            prepared_backend_pids.append(backend_pid)
        assert len(set(prepared_backend_pids)) == 2

        # Hold the payment row while already-warmed contenders are queued in a
        # controlled order.
        await lock_transaction.start()
        await blocker.fetchrow(
            "SELECT id FROM supplier_payments WHERE organization_id=$1 AND id=$2 FOR UPDATE",
            organization_id, payment_id,
        )

        async def allocate(session, backend_pid: int):
            contender_backend_pids.add(backend_pid)
            backend_pid_queue.put_nowait(backend_pid)
            service = SupplierPaymentService(session)
            try:
                result = await service.allocate(
                    organization_id, creator_id, payment_id,
                    SupplierPaymentAllocationCreate(
                        invoice_id=invoice_id, amount=Decimal("40.00")
                    ),
                    allocation_key,
                )
                return ("accepted", result.id, backend_pid)
            except HTTPException as exc:
                return ("rejected", exc.status_code, backend_pid)

        async def reverse(session, backend_pid: int):
            contender_backend_pids.add(backend_pid)
            backend_pid_queue.put_nowait(backend_pid)
            service = SupplierPaymentService(session)
            try:
                result = await service.reverse(
                    organization_id, manager_id, payment_id,
                    SupplierPaymentReverse(reason="Concurrent allocation reversal race"),
                    reversal_key,
                )
                return ("accepted", result["status"], backend_pid)
            except HTTPException as exc:
                return ("rejected", exc.status_code, backend_pid)

        # Queue the selected first contender before starting the second one.
        # PostgreSQL's row-lock queue then gives us deterministic coverage of
        # both legal serialization orders across the two parametrized runs.
        first_task = asyncio.create_task(
            allocate(contender_sessions[0], prepared_backend_pids[0])
            if first_lock_owner == "allocation"
            else reverse(contender_sessions[0], prepared_backend_pids[0])
        )
        tasks.append(first_task)
        first_backend_pid = await asyncio.wait_for(backend_pid_queue.get(), timeout=10)
        contender_backend_pids.add(first_backend_pid)

        async def waiting_backend_pids() -> set[int]:
            # pg_blocking_pids() is the authoritative relationship: it also
            # covers heavyweight lock waits whose wait_event representation
            # can vary by PostgreSQL version and lock type.
            rows = await blocker.fetch(
                """
                SELECT pid
                  FROM pg_stat_activity
                 WHERE pid = ANY($1::int[])
                   AND cardinality(pg_blocking_pids(pid)) > 0
                """,
                list(contender_backend_pids),
            )
            return {row["pid"] for row in rows}

        async def contender_diagnostics() -> list[dict]:
            rows = await blocker.fetch(
                """
                SELECT pid, state, wait_event_type, wait_event,
                       pg_blocking_pids(pid) AS blocking_pids,
                       left(query, 500) AS query
                  FROM pg_stat_activity
                 WHERE pid = ANY($1::int[])
                 ORDER BY pid
                """,
                list(contender_backend_pids),
            )
            return [dict(row) for row in rows]

        # Do not synchronize on an ORM method call: the service may change its
        # initial read implementation. Observe the actual PostgreSQL lock wait
        # from the privileged connection, which is the condition this test
        # needs to establish.
        first_waiting: set[int] = set()
        for _ in range(100):
            if len(contender_backend_pids) == 1:
                first_waiting = await waiting_backend_pids()
                if first_waiting == contender_backend_pids:
                    break
            await asyncio.sleep(0.05)
        assert len(contender_backend_pids) == 1
        assert first_waiting == contender_backend_pids

        second_task = asyncio.create_task(
            reverse(contender_sessions[1], prepared_backend_pids[1])
            if first_lock_owner == "allocation"
            else allocate(contender_sessions[1], prepared_backend_pids[1])
        )
        tasks.append(second_task)
        second_backend_pid = await asyncio.wait_for(backend_pid_queue.get(), timeout=10)
        contender_backend_pids.add(second_backend_pid)
        assert second_backend_pid != first_backend_pid
        # Confirm both independent backends are queued on the same payment
        # lock before releasing the privileged blocker.
        waiting_pids: set[int] = set()
        for _ in range(100):
            waiting_pids = await waiting_backend_pids()
            if waiting_pids == contender_backend_pids:
                break
            await asyncio.sleep(0.05)
        assert len(contender_backend_pids) == 2
        assert waiting_pids == contender_backend_pids, (
            "both contenders must be blocked by PostgreSQL before releasing "
            f"the privileged row lock; observed={await contender_diagnostics()!r}"
        )

        await lock_transaction.commit()
        lock_released = True
        first_result, second_result = await asyncio.gather(*tasks)
        if first_lock_owner == "allocation":
            allocation_result, reversal_result = first_result, second_result
        else:
            reversal_result, allocation_result = first_result, second_result

        assert allocation_result[2] != reversal_result[2]
        assert reversal_result[0] == "accepted"
        assert reversal_result[1] == "REVERSED"
        if first_lock_owner == "allocation":
            assert allocation_result[0] == "accepted"
        else:
            assert allocation_result[0] == "rejected"
            assert allocation_result[1] == 409

        assert await blocker.fetchval(
            "SELECT count(*) FROM supplier_payment_reversals WHERE organization_id=$1 AND payment_id=$2",
            organization_id, payment_id,
        ) == 1
        allocation_count = await blocker.fetchval(
            "SELECT count(*) FROM supplier_payment_allocations WHERE organization_id=$1 AND payment_id=$2",
            organization_id, payment_id,
        )
        assert allocation_count == (1 if allocation_result[0] == "accepted" else 0)

        # The reversal is terminal. An allocation that acquired the payment
        # lock first remains immutable history; otherwise no allocation exists.
        terminal_state = await blocker.fetchrow(
            """
            SELECT reversal.reversed_at,
                   reversal.reason,
                   allocation.amount AS allocation_amount,
                   allocation.created_at AS allocation_created_at
              FROM supplier_payment_reversals AS reversal
              LEFT JOIN supplier_payment_allocations AS allocation
                ON allocation.organization_id = reversal.organization_id
               AND allocation.payment_id = reversal.payment_id
             WHERE reversal.organization_id=$1
               AND reversal.payment_id=$2
            """,
            organization_id, payment_id,
        )
        assert terminal_state is not None
        assert terminal_state["reason"] == "Concurrent allocation reversal race"
        if allocation_count:
            assert Decimal(terminal_state["allocation_amount"]) == Decimal("40.00")
            # Lock acquisition order is established by the service outcomes above.
            # Do not compare timestamps: reversed_at uses the application clock,
            # while allocation.created_at is database-generated, so clock skew
            # and transaction start times make cross-clock ordering unreliable.
        else:
            assert terminal_state["allocation_amount"] is None
            assert terminal_state["allocation_created_at"] is None

        assert await blocker.fetchval(
            """
            SELECT count(*) FROM audit_logs
             WHERE organization_id=$1 AND action='SUPPLIER_PAYMENT_REVERSED'
               AND request_id=$2
            """,
            organization_id, reversal_key,
        ) == 1
        assert await blocker.fetchval(
            """
            SELECT count(*) FROM audit_logs
             WHERE organization_id=$1 AND action='SUPPLIER_PAYMENT_ALLOCATED'
               AND request_id=$2
            """,
            organization_id, allocation_key,
        ) == allocation_count
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if not lock_released:
            try:
                await lock_transaction.rollback()
            except Exception:
                pass
        for contender_session in contender_sessions:
            await contender_session.close()
        await engine.dispose()
        try:
            await blocker.execute("SET session_replication_role = replica")
            await blocker.execute(
                "DELETE FROM audit_logs WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM supplier_payment_allocations WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM supplier_payment_reversals WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM supplier_payments WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM supplier_invoices WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM suppliers WHERE organization_id=$1",
                organization_id,
            )
            await blocker.execute(
                "DELETE FROM users WHERE id=ANY($1::text[])",
                [creator_id, manager_id],
            )
            await blocker.execute(
                "DELETE FROM organizations WHERE id=$1",
                organization_id,
            )
        finally:
            await blocker.execute("SET session_replication_role = origin")
            await blocker.close()
