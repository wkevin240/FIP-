import asyncio
import os
from datetime import date
from decimal import Decimal
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.schemas.supplier_payment import SupplierPaymentCreate, SupplierPaymentReverse, SupplierPaymentWorklistStatus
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
