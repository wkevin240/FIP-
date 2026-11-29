import os
from contextlib import asynccontextmanager

import asyncpg
import pytest


async def connect_postgres() -> asyncpg.Connection | None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        return None
    return await asyncpg.connect(
        host=server,
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "fip_user"),
        password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )


@asynccontextmanager
async def rollback_transaction(connection: asyncpg.Connection):
    transaction = connection.transaction()
    await transaction.start()
    try:
        yield
    finally:
        await transaction.rollback()


async def insert_fixture(connection: asyncpg.Connection, suffix: str) -> None:
    organization_id = f"receipt-org-{suffix}"
    user_id = f"receipt-user-{suffix}"
    issuer_id = f"receipt-issuer-{suffix}"
    customer_id = f"receipt-customer-{suffix}"
    invoice_id = f"receipt-invoice-{suffix}"
    receipt_id = f"receipt-source-{suffix}"

    await connection.execute(
        "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
        organization_id,
        organization_id,
    )
    for actor_id, label in ((user_id, "creator"), (issuer_id, "issuer")):
        await connection.execute(
            """
            INSERT INTO users (id, email, full_name, hashed_password, is_active, is_superuser)
            VALUES ($1, $2, $3, $4, TRUE, FALSE)
            """,
            actor_id,
            f"{actor_id}@example.invalid",
            f"Receipt allocation {label}",
            "not-a-real-password-hash",
        )

    for actor_id in (user_id, issuer_id):
        await connection.execute(
            """
            INSERT INTO organization_memberships (
                id, user_id, organization_id, role, is_active
            ) VALUES ($1, $2, $3, 'USER', TRUE)
            """,
            f"receipt-membership-{actor_id}",
            actor_id,
            organization_id,
        )
    await connection.execute(
        """
        INSERT INTO customers (
            id, organization_id, code, legal_name, is_active, created_by, updated_by
        ) VALUES ($1, $2, $3, $4, TRUE, $5, $5)
        """,
        customer_id,
        organization_id,
        f"C-{suffix.upper()}",
        "Receipt allocation customer",
        user_id,
    )
    await connection.execute(
        """
        INSERT INTO customer_invoices (
            id, organization_id, customer_id, invoice_number,
            invoice_date, due_date, currency_code,
            subtotal, tax_amount, total_amount, status,
            issued_by, issued_at, created_by, updated_by
        ) VALUES (
            $1, $2, $3, $4, DATE '2026-11-01', DATE '2026-11-30',
            'XAF', 100.00, 19.25, 119.25, 'ISSUED',
            $5, TIMESTAMPTZ '2026-11-20 10:00:00+00', $6, $6
        )
        """,
        invoice_id,
        organization_id,
        customer_id,
        f"INV-{suffix}",
        issuer_id,
        user_id,
    )
    await connection.execute(
        """
        INSERT INTO customer_receipts (
            id, organization_id, customer_id, receipt_number,
            receipt_date, currency_code, amount, created_by
        ) VALUES ($1, $2, $3, $4, DATE '2026-11-20', 'XAF', 100.00, $5)
        """,
        receipt_id,
        organization_id,
        customer_id,
        f"RCPT-{suffix}",
        user_id,
    )


async def insert_reversal(
    connection: asyncpg.Connection,
    *,
    suffix: str,
    reversal_id: str,
    allocation_id: str,
    amount: str,
    reason: str = "Correction of an erroneous allocation",
    organization_id: str | None = None,
    reversed_by: str | None = None,
) -> None:
    await connection.execute(
        """
        INSERT INTO customer_receipt_allocation_reversals (
            id, organization_id, allocation_id, receipt_id, invoice_id,
            customer_id, amount, reason, reversed_by, reversed_at
        ) VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8, $9,
            TIMESTAMPTZ '2026-11-29 12:00:00+00'
        )
        """,
        reversal_id,
        organization_id or f"receipt-org-{suffix}",
        allocation_id,
        f"receipt-source-{suffix}",
        f"receipt-invoice-{suffix}",
        f"receipt-customer-{suffix}",
        amount,
        reason,
        reversed_by or f"receipt-issuer-{suffix}",
    )


async def insert_allocation(
    connection: asyncpg.Connection,
    *,
    suffix: str,
    allocation_id: str,
    amount: str,
    receipt_id: str | None = None,
    invoice_id: str | None = None,
    idempotency_key: str | None = None,
    allocated_by: str | None = None,
) -> None:
    await connection.execute(
        """
        INSERT INTO customer_receipt_allocations (
            id, organization_id, receipt_id, invoice_id, customer_id,
            amount, idempotency_key, idempotency_hash, allocated_by, allocated_at
        ) VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8, $9, TIMESTAMPTZ '2026-11-20 11:00:00+00'
        )
        """,
        allocation_id,
        f"receipt-org-{suffix}",
        receipt_id or f"receipt-source-{suffix}",
        invoice_id or f"receipt-invoice-{suffix}",
        f"receipt-customer-{suffix}",
        amount,
        idempotency_key or f"key-{allocation_id}",
        "a" * 64,
        allocated_by or f"receipt-user-{suffix}",
    )


@pytest.mark.asyncio
async def test_customer_receipt_tables_constraints_and_triggers_are_deployed():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        for table_name in ("customer_receipts", "customer_receipt_allocations", "customer_receipt_allocation_reversals"):
            table = await connection.fetchval("SELECT to_regclass($1)", f"public.{table_name}")
            assert table == table_name

        rows = await connection.fetch(
            """
            SELECT conname, contype::text AS contype, convalidated
            FROM pg_constraint
            WHERE conrelid IN (
                'public.customer_receipts'::regclass,
                'public.customer_receipt_allocations'::regclass,
                'public.customer_receipt_allocation_reversals'::regclass,
                'public.customer_invoices'::regclass
            )
            """
        )
        constraints = {row["conname"]: row for row in rows}
        required = {
            "uq_customer_receipts_organization_number": "u",
            "uq_customer_receipts_org_customer_id": "u",
            "ck_customer_receipts_amount_positive": "c",
            "uq_customer_receipt_allocations_org_idempotency": "u",
            "fk_customer_receipt_allocations_receipt_customer": "f",
            "fk_customer_receipt_allocations_invoice_customer": "f",
            "ck_customer_receipt_allocations_amount_positive": "c",
            "uq_customer_receipt_allocations_organization_id": "u",
            "uq_customer_receipt_allocation_reversals_org_allocation": "u",
            "fk_customer_receipt_allocation_reversals_allocation": "f",
            "fk_customer_receipt_allocation_reversals_receipt_customer": "f",
            "fk_customer_receipt_allocation_reversals_invoice_customer": "f",
            "ck_customer_receipt_allocation_reversals_amount_positive": "c",
            "uq_customer_invoices_org_customer_id": "u",
            "ck_customer_invoice_issuer_differs_from_creator": "c",
        }
        for name, kind in required.items():
            assert name in constraints, f"missing constraint: {name}"
            assert constraints[name]["contype"] == kind
            assert constraints[name]["convalidated"] is True

        trigger_rows = await connection.fetch(
            """
            SELECT tgname, pg_get_triggerdef(oid) AS definition
            FROM pg_trigger
            WHERE NOT tgisinternal
              AND tgrelid IN (
                  'public.customer_receipts'::regclass,
                  'public.customer_receipt_allocations'::regclass,
                  'public.customer_receipt_allocation_reversals'::regclass,
                  'public.customer_invoices'::regclass
              )
            """
        )
        definitions = {row["tgname"]: row["definition"] for row in trigger_rows}
        assert "trg_customer_receipt_allocation_guard" in definitions
        assert "trg_customer_receipts_immutable" in definitions
        assert "trg_customer_receipt_allocations_immutable" in definitions
        assert "trg_customer_receipt_allocation_reversal_guard" in definitions
        assert "trg_customer_receipt_allocation_reversals_immutable" in definitions
        assert "trg_customer_invoices_issued_immutable" in definitions
        assert "trg_customer_receipts_actor_membership_guard" in definitions
        assert "trg_customer_receipt_allocations_actor_membership_guard" in definitions
        assert "trg_customer_receipt_allocation_reversals_actor_membership_guard" in definitions
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_database_rejects_receipt_and_invoice_overallocation():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            await insert_fixture(connection, "limits")

            await insert_allocation(
                connection,
                suffix="limits",
                allocation_id="receipt-allocation-first",
                amount="70.00",
            )
            with pytest.raises(asyncpg.PostgresError) as receipt_error:
                async with connection.transaction():
                    await insert_allocation(
                        connection,
                        suffix="limits",
                        allocation_id="receipt-allocation-receipt-over",
                        amount="40.00",
                    )
            assert receipt_error.value.sqlstate == "23514"

            await connection.execute(
                """
                INSERT INTO customer_receipts (
                    id, organization_id, customer_id, receipt_number,
                    receipt_date, currency_code, amount, created_by
                ) VALUES (
                    'receipt-source-invoice-over', 'receipt-org-limits',
                    'receipt-customer-limits', 'RCPT-LIMITS-2',
                    DATE '2026-11-21', 'XAF', 200.00, 'receipt-user-limits'
                )
                """
            )
            await insert_allocation(
                connection,
                suffix="limits",
                allocation_id="receipt-allocation-invoice-first",
                amount="40.00",
                receipt_id="receipt-source-invoice-over",
            )
            with pytest.raises(asyncpg.PostgresError) as invoice_error:
                async with connection.transaction():
                    await insert_allocation(
                        connection,
                        suffix="limits",
                        allocation_id="receipt-allocation-invoice-over",
                        amount="10.00",
                        receipt_id="receipt-source-invoice-over",
                    )
            assert invoice_error.value.sqlstate == "23514"
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_database_rejects_cross_customer_allocation_and_immutable_mutations():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            await insert_fixture(connection, "immutability")
            await insert_allocation(
                connection,
                suffix="immutability",
                allocation_id="receipt-allocation-immutable",
                amount="25.00",
            )

            with pytest.raises(asyncpg.PostgresError) as issuer_error:
                async with connection.transaction():
                    await connection.execute(
                        """
                        INSERT INTO customer_invoices (
                            id, organization_id, customer_id, invoice_number,
                            invoice_date, due_date, currency_code,
                            subtotal, tax_amount, total_amount, status,
                            issued_by, issued_at, created_by, updated_by
                        ) VALUES (
                            'receipt-invoice-self-issued', 'receipt-org-immutability',
                            'receipt-customer-immutability', 'INV-SELF',
                            DATE '2026-11-01', DATE '2026-11-30', 'XAF',
                            10.00, 0.00, 10.00, 'ISSUED',
                            'receipt-user-immutability',
                            TIMESTAMPTZ '2026-11-20 10:00:00+00',
                            'receipt-user-immutability', 'receipt-user-immutability'
                        )
                        """
                    )
            assert issuer_error.value.sqlstate == "23514"

            await connection.execute(
                """
                INSERT INTO customers (
                    id, organization_id, code, legal_name, is_active, created_by, updated_by
                ) VALUES (
                    'receipt-customer-other', 'receipt-org-immutability',
                    'C-OTHER', 'Other customer', TRUE,
                    'receipt-user-immutability', 'receipt-user-immutability'
                )
                """
            )
            await connection.execute(
                """
                INSERT INTO customer_invoices (
                    id, organization_id, customer_id, invoice_number,
                    invoice_date, due_date, currency_code,
                    subtotal, tax_amount, total_amount, status,
                    issued_by, issued_at, created_by, updated_by
                ) VALUES (
                    'receipt-invoice-other', 'receipt-org-immutability',
                    'receipt-customer-other', 'INV-OTHER',
                    DATE '2026-11-01', DATE '2026-11-30', 'XAF',
                    100.00, 0.00, 100.00, 'ISSUED',
                    'receipt-issuer-immutability',
                    TIMESTAMPTZ '2026-11-20 10:00:00+00',
                    'receipt-user-immutability', 'receipt-user-immutability'
                )
                """
            )
            with pytest.raises(asyncpg.ForeignKeyViolationError):
                async with connection.transaction():
                    await insert_allocation(
                        connection,
                        suffix="immutability",
                        allocation_id="receipt-allocation-cross-customer",
                        amount="10.00",
                        invoice_id="receipt-invoice-other",
                    )

            with pytest.raises(asyncpg.PostgresError) as allocation_error:
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE customer_receipt_allocations
                           SET amount = 30.00
                         WHERE id = 'receipt-allocation-immutable'
                        """
                    )
            assert allocation_error.value.sqlstate == "55000"

            with pytest.raises(asyncpg.PostgresError) as receipt_error:
                async with connection.transaction():
                    await connection.execute(
                        "DELETE FROM customer_receipts WHERE id = 'receipt-source-immutability'"
                    )
            assert receipt_error.value.sqlstate == "55000"

            with pytest.raises(asyncpg.PostgresError) as invoice_error:
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE customer_invoices
                           SET total_amount = 200.00
                         WHERE id = 'receipt-invoice-immutability'
                        """
                    )
            assert invoice_error.value.sqlstate == "55000"
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_database_rejects_draft_invoice_currency_mismatch_and_mutation_during_issue():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            await insert_fixture(connection, "state-guards")
            await connection.execute(
                """
                INSERT INTO customer_invoices (
                    id, organization_id, customer_id, invoice_number,
                    invoice_date, due_date, currency_code,
                    subtotal, tax_amount, total_amount, status,
                    issued_by, issued_at, created_by, updated_by
                ) VALUES (
                    'receipt-invoice-draft', 'receipt-org-state-guards',
                    'receipt-customer-state-guards', 'INV-DRAFT',
                    DATE '2026-11-01', DATE '2026-11-30', 'XAF',
                    50.00, 0.00, 50.00, 'DRAFT',
                    NULL, NULL, 'receipt-user-state-guards', 'receipt-user-state-guards'
                )
                """
            )
            with pytest.raises(asyncpg.PostgresError) as draft_error:
                async with connection.transaction():
                    await insert_allocation(
                        connection,
                        suffix="state-guards",
                        allocation_id="receipt-allocation-draft",
                        amount="10.00",
                        invoice_id="receipt-invoice-draft",
                    )
            assert draft_error.value.sqlstate == "23514"

            await connection.execute(
                """
                INSERT INTO customer_invoices (
                    id, organization_id, customer_id, invoice_number,
                    invoice_date, due_date, currency_code,
                    subtotal, tax_amount, total_amount, status,
                    issued_by, issued_at, created_by, updated_by
                ) VALUES (
                    'receipt-invoice-usd', 'receipt-org-state-guards',
                    'receipt-customer-state-guards', 'INV-USD',
                    DATE '2026-11-01', DATE '2026-11-30', 'USD',
                    50.00, 0.00, 50.00, 'ISSUED',
                    'receipt-issuer-state-guards',
                    TIMESTAMPTZ '2026-11-20 10:00:00+00',
                    'receipt-user-state-guards', 'receipt-user-state-guards'
                )
                """
            )
            with pytest.raises(asyncpg.PostgresError) as currency_error:
                async with connection.transaction():
                    await insert_allocation(
                        connection,
                        suffix="state-guards",
                        allocation_id="receipt-allocation-currency",
                        amount="10.00",
                        invoice_id="receipt-invoice-usd",
                    )
            assert currency_error.value.sqlstate == "23514"

            with pytest.raises(asyncpg.PostgresError) as issue_error:
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE customer_invoices
                           SET status = 'ISSUED',
                               issued_by = 'receipt-issuer-state-guards',
                               issued_at = TIMESTAMPTZ '2026-11-20 12:00:00+00',
                               subtotal = 75.00,
                               total_amount = 75.00
                         WHERE id = 'receipt-invoice-draft'
                        """
                    )
            assert issue_error.value.sqlstate == "55000"
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_database_reversal_releases_balances_and_preserves_append_only_history():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            await insert_fixture(connection, "reversal")
            await insert_allocation(
                connection,
                suffix="reversal",
                allocation_id="receipt-allocation-to-reverse",
                amount="60.00",
            )
            with pytest.raises(asyncpg.PostgresError) as same_actor_error:
                async with connection.transaction():
                    await insert_reversal(
                        connection,
                        suffix="reversal",
                        reversal_id="receipt-allocation-reversal-same-actor",
                        allocation_id="receipt-allocation-to-reverse",
                        amount="60.00",
                        reversed_by="receipt-user-reversal",
                    )
            assert same_actor_error.value.sqlstate == "23514"

            await insert_reversal(
                connection,
                suffix="reversal",
                reversal_id="receipt-allocation-reversal-1",
                allocation_id="receipt-allocation-to-reverse",
                amount="60.00",
            )

            active_total = await connection.fetchval(
                """
                SELECT COALESCE(SUM(a.amount), 0)
                FROM customer_receipt_allocations AS a
                WHERE a.organization_id = 'receipt-org-reversal'
                  AND a.receipt_id = 'receipt-source-reversal'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM customer_receipt_allocation_reversals AS r
                      WHERE r.organization_id = a.organization_id
                        AND r.allocation_id = a.id
                  )
                """
            )
            assert active_total == 0

            # The full reversal releases both receipt and invoice capacity.
            await insert_allocation(
                connection,
                suffix="reversal",
                allocation_id="receipt-allocation-after-reversal",
                amount="100.00",
            )

            with pytest.raises(asyncpg.PostgresError) as over_allocation:
                async with connection.transaction():
                    await insert_allocation(
                        connection,
                        suffix="reversal",
                        allocation_id="receipt-allocation-after-reversal-over",
                        amount="0.01",
                    )
            assert over_allocation.value.sqlstate == "23514"

            with pytest.raises(asyncpg.UniqueViolationError):
                async with connection.transaction():
                    await insert_reversal(
                        connection,
                        suffix="reversal",
                        reversal_id="receipt-allocation-reversal-duplicate",
                        allocation_id="receipt-allocation-to-reverse",
                        amount="60.00",
                    )

            with pytest.raises(asyncpg.PostgresError) as amount_error:
                async with connection.transaction():
                    await insert_reversal(
                        connection,
                        suffix="reversal",
                        reversal_id="receipt-allocation-reversal-wrong-amount",
                        allocation_id="receipt-allocation-after-reversal",
                        amount="99.99",
                    )
            assert amount_error.value.sqlstate == "23514"

            with pytest.raises(asyncpg.PostgresError) as update_error:
                async with connection.transaction():
                    await connection.execute(
                        """
                        UPDATE customer_receipt_allocation_reversals
                           SET reason = 'Edited after the fact'
                         WHERE id = 'receipt-allocation-reversal-1'
                        """
                    )
            assert update_error.value.sqlstate == "55000"

            with pytest.raises(asyncpg.PostgresError) as delete_error:
                async with connection.transaction():
                    await connection.execute(
                        """
                        DELETE FROM customer_receipt_allocation_reversals
                         WHERE id = 'receipt-allocation-reversal-1'
                        """
                    )
            assert delete_error.value.sqlstate == "55000"
    finally:
        await connection.close()



async def insert_actor(
    connection: asyncpg.Connection,
    *,
    actor_id: str,
    organization_id: str,
    user_active: bool = True,
    membership_active: bool = True,
) -> None:
    await connection.execute(
        """
        INSERT INTO users (id, email, full_name, hashed_password, is_active, is_superuser)
        VALUES ($1, $2, $3, $4, $5, FALSE)
        """,
        actor_id,
        f"{actor_id}@example.invalid",
        actor_id,
        "not-a-real-password-hash",
        user_active,
    )
    await connection.execute(
        """
        INSERT INTO organization_memberships (
            id, user_id, organization_id, role, is_active
        ) VALUES ($1, $2, $3, 'USER', $4)
        """,
        f"receipt-membership-{actor_id}",
        actor_id,
        organization_id,
        membership_active,
    )


@pytest.mark.asyncio
async def test_database_requires_active_tenant_actor_for_receipt_lifecycle_writes():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            suffix = "actor-boundary"
            organization_id = f"receipt-org-{suffix}"
            await insert_fixture(connection, suffix)

            foreign_organization_id = f"receipt-foreign-org-{suffix}"
            await connection.execute(
                "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
                foreign_organization_id,
                foreign_organization_id,
            )

            foreign_actor = f"receipt-foreign-actor-{suffix}"
            inactive_membership_actor = f"receipt-inactive-membership-actor-{suffix}"
            inactive_user_actor = f"receipt-inactive-user-actor-{suffix}"
            await insert_actor(
                connection,
                actor_id=foreign_actor,
                organization_id=foreign_organization_id,
            )
            await insert_actor(
                connection,
                actor_id=inactive_membership_actor,
                organization_id=organization_id,
                membership_active=False,
            )
            await insert_actor(
                connection,
                actor_id=inactive_user_actor,
                organization_id=organization_id,
                user_active=False,
            )

            invalid_actors = (
                foreign_actor,
                inactive_membership_actor,
                inactive_user_actor,
            )

            for index, actor_id in enumerate(invalid_actors):
                with pytest.raises(asyncpg.PostgresError) as receipt_error:
                    async with connection.transaction():
                        await connection.execute(
                            """
                            INSERT INTO customer_receipts (
                                id, organization_id, customer_id, receipt_number,
                                receipt_date, currency_code, amount, created_by
                            ) VALUES (
                                $1, $2, $3, $4, DATE '2026-11-21', 'XAF', 10.00, $5
                            )
                            """,
                            f"receipt-rejected-actor-{index}-{suffix}",
                            organization_id,
                            f"receipt-customer-{suffix}",
                            f"RCPT-REJECTED-ACTOR-{index}-{suffix}",
                            actor_id,
                        )
                assert receipt_error.value.sqlstate == "23514"

            for index, actor_id in enumerate(invalid_actors):
                with pytest.raises(asyncpg.PostgresError) as allocation_error:
                    async with connection.transaction():
                        await insert_allocation(
                            connection,
                            suffix=suffix,
                            allocation_id=f"receipt-allocation-rejected-actor-{index}-{suffix}",
                            amount="10.00",
                            allocated_by=actor_id,
                        )
                assert allocation_error.value.sqlstate == "23514"

            valid_allocation_id = f"receipt-allocation-valid-actor-{suffix}"
            await insert_allocation(
                connection,
                suffix=suffix,
                allocation_id=valid_allocation_id,
                amount="10.00",
            )

            for index, actor_id in enumerate(invalid_actors):
                with pytest.raises(asyncpg.PostgresError) as reversal_error:
                    async with connection.transaction():
                        await insert_reversal(
                            connection,
                            suffix=suffix,
                            reversal_id=f"receipt-reversal-rejected-actor-{index}-{suffix}",
                            allocation_id=valid_allocation_id,
                            amount="10.00",
                            reversed_by=actor_id,
                        )
                assert reversal_error.value.sqlstate == "23514"
    finally:
        await connection.close()
