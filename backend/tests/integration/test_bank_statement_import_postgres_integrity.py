import hashlib
import os
from decimal import Decimal
from contextlib import asynccontextmanager
from uuid import uuid4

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


async def connect_postgres_cleanup() -> asyncpg.Connection | None:
    """Connect with the CI-only privileged identity for trigger-boundary tests."""
    server = os.getenv("POSTGRES_SERVER")
    user = os.getenv("POSTGRES_CLEANUP_USER")
    password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not user or not password:
        return None
    return await asyncpg.connect(
        host=server,
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=user,
        password=password,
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


async def create_bank_profile(
    connection: asyncpg.Connection,
    *,
    organization_id: str | None = None,
    actor_id: str | None = None,
) -> tuple[str, str, str, str]:
    suffix = uuid4().hex
    organization_id = organization_id or f"bank-org-{suffix}"
    actor_id = actor_id or f"bank-user-{suffix}"
    ledger_account_id = f"bank-ledger-{suffix}"
    bank_account_id = f"bank-profile-{suffix}"

    if await connection.fetchval("SELECT 1 FROM organizations WHERE id = $1", organization_id) is None:
        await connection.execute(
            "INSERT INTO organizations (id, name, is_active) VALUES ($1, $2, TRUE)",
            organization_id,
            organization_id,
        )
    if await connection.fetchval("SELECT 1 FROM users WHERE id = $1", actor_id) is None:
        await connection.execute(
            """
            INSERT INTO users (id, email, full_name, hashed_password, is_active, is_superuser)
            VALUES ($1, $2, 'Bank import integration actor', 'not-a-real-password-hash', TRUE, FALSE)
            """,
            actor_id,
            f"{actor_id}@example.invalid",
        )
    if await connection.fetchval(
        "SELECT 1 FROM organization_memberships WHERE organization_id = $1 AND user_id = $2",
        organization_id,
        actor_id,
    ) is None:
        await connection.execute(
            """
            INSERT INTO organization_memberships (id, user_id, organization_id, role, is_active)
            VALUES ($1, $2, $3, 'ACCOUNTANT', TRUE)
            """,
            f"bank-membership-{suffix}",
            actor_id,
            organization_id,
        )

    await connection.execute(
        """
        INSERT INTO accounts (
            id, organization_id, code, name, is_active, account_type, level, path
        ) VALUES ($1, $2, $3, 'Bank ledger account', TRUE, 'ASSET', 1, '/BANK/')
        """,
        ledger_account_id,
        organization_id,
        f"B{suffix[:10].upper()}",
    )
    await connection.execute(
        """
        INSERT INTO treasury_bank_accounts (
            id, organization_id, ledger_account_id, bank_name, account_name,
            currency_code, is_active, created_by
        ) VALUES ($1, $2, $3, 'Integration bank', 'Operating account', 'XAF', TRUE, $4)
        """,
        bank_account_id,
        organization_id,
        ledger_account_id,
        actor_id,
    )
    return organization_id, actor_id, bank_account_id, ledger_account_id


async def insert_import(
    connection: asyncpg.Connection,
    *,
    organization_id: str,
    actor_id: str,
    bank_account_id: str,
    import_id: str,
    idempotency_key: str,
    row_count: int = 1,
    imported_count: int = 1,
    duplicate_count: int = 0,
    source_content: bytes | None = None,
    source_size_bytes: int | None = None,
    content_hash: str | None = None,
    format_version: str = "CSV_V1",
    opening_balance: str | None = None,
    closing_balance: str | None = None,
) -> None:
    await connection.execute(
        """
        INSERT INTO bank_statement_imports (
            id, organization_id, treasury_bank_account_id, imported_by_user_id,
            idempotency_key, content_hash, source_filename, format_version,
            row_count, imported_count, duplicate_count, status, source_content, source_size_bytes,
            opening_balance, closing_balance
        ) VALUES ($1, $2, $3, $4, $5, $6, 'statement.csv', $7, $8, $9, $10, 'COMPLETED', $11, $12, $13, $14)
        """,
        import_id,
        organization_id,
        bank_account_id,
        actor_id,
        idempotency_key,
        content_hash or "a" * 64,
        format_version,
        row_count,
        imported_count,
        duplicate_count,
        source_content,
        source_size_bytes,
        Decimal(opening_balance) if opening_balance is not None else None,
        Decimal(closing_balance) if closing_balance is not None else None,
    )


async def insert_transaction(
    connection: asyncpg.Connection,
    *,
    organization_id: str,
    bank_account_id: str,
    import_id: str,
    transaction_id: str,
    external_id: str,
    row_hash: str,
    amount: str = "125.00",
    running_balance: str | None = None,
) -> None:
    await connection.execute(
        """
        INSERT INTO bank_transactions (
            id, organization_id, treasury_bank_account_id, source_import_id,
            transaction_date, value_date, amount, description, reference,
            external_id, row_hash, running_balance
        ) VALUES ($1, $2, $3, $4, DATE '2026-11-28', NULL, $5,
                  'Statement movement', NULL, $6, $7, $8)
        """,
        transaction_id,
        organization_id,
        bank_account_id,
        import_id,
        Decimal(amount),
        external_id,
        row_hash,
        Decimal(running_balance) if running_balance is not None else None,
    )


async def insert_line(
    connection: asyncpg.Connection,
    *,
    organization_id: str,
    import_id: str,
    line_id: str,
    transaction_id: str,
    external_id: str,
    row_hash: str,
    line_number: int = 2,
    status: str = "IMPORTED",
) -> None:
    await connection.execute(
        """
        INSERT INTO bank_statement_import_lines (
            id, organization_id, statement_import_id, line_number,
            external_id, bank_transaction_id, row_hash, status
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        """,
        line_id,
        organization_id,
        import_id,
        line_number,
        external_id,
        transaction_id,
        row_hash,
        status,
    )


@pytest.mark.asyncio
async def test_bank_statement_schema_constraints_and_triggers_are_deployed():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            table_names = (
                "treasury_bank_accounts",
                "bank_statement_imports",
                "bank_transactions",
                "bank_statement_import_lines",
            )
            for table_name in table_names:
                assert await connection.fetchval(
                    "SELECT to_regclass($1)",
                    f"public.{table_name}",
                ) == table_name

            rows = await connection.fetch(
                """
                SELECT conname, contype::text AS contype, convalidated
                FROM pg_constraint
                WHERE conrelid IN (
                    'public.accounts'::regclass,
                    'public.treasury_bank_accounts'::regclass,
                    'public.bank_statement_imports'::regclass,
                    'public.bank_transactions'::regclass,
                    'public.bank_statement_import_lines'::regclass
                )
                """
            )
            constraints = {row["conname"]: row for row in rows}
            required = {
                "uq_accounts_organization_id_id": "u",
                "uq_treasury_bank_accounts_org_id": "u",
                "uq_treasury_bank_accounts_org_ledger": "u",
                "fk_treasury_bank_accounts_org_ledger": "f",
                "uq_bank_statement_imports_org_idempotency": "u",
                "fk_bank_statement_imports_org_account": "f",
                "uq_bank_transactions_org_account_external": "u",
                "fk_bank_transactions_org_source_import": "f",
                "fk_bank_transactions_org_bank_account": "f",
                "uq_bank_statement_import_lines_org_number": "u",
                "fk_bank_statement_import_lines_org_import": "f",
                "fk_bank_statement_import_lines_org_transaction": "f",
                "ck_bank_statement_imports_count_reconciliation": "c",
                "ck_bank_statement_imports_source_evidence_integrity": "c",
                "ck_bank_statement_imports_format_version": "c",
                "ck_bank_statement_imports_balance_contract": "c",
                "ck_bank_statement_imports_balances_finite": "c",
                "ck_bank_transactions_running_balance_finite": "c",
            }
            for name, kind in required.items():
                assert name in constraints, f"missing constraint: {name}"
                assert constraints[name]["contype"] == kind
                assert constraints[name]["convalidated"] is True

            trigger_rows = await connection.fetch(
                """
                SELECT tgname
                FROM pg_trigger
                WHERE NOT tgisinternal
                  AND tgrelid IN (
                    'public.treasury_bank_accounts'::regclass,
                    'public.bank_statement_imports'::regclass,
                    'public.bank_transactions'::regclass,
                    'public.bank_statement_import_lines'::regclass
                  )
                """
            )
            trigger_names = {row["tgname"] for row in trigger_rows}
            assert {
                "trg_treasury_bank_account_actor",
                "trg_treasury_bank_account_ledger",
                "trg_treasury_bank_account_config",
                "trg_bank_statement_import_actor",
                "trg_bank_statement_import_source",
                "trg_bank_transaction_source",
                "trg_bank_statement_import_line_guard",
                "trg_bank_statement_balance_batch",
                "trg_bank_import_counts_batch",
                "trg_bank_import_counts_line",
                "trg_bank_transactions_immutable",
                "trg_bank_imports_immutable",
                "trg_bank_import_lines_immutable",
                "trg_treasury_bank_accounts_no_truncate",
                "trg_bank_statement_imports_no_truncate",
                "trg_bank_transactions_no_truncate",
                "trg_bank_statement_import_lines_no_truncate",
            }.issubset(trigger_names)
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_import_requires_active_tenant_actor_and_bank_profile():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            organization_id, actor_id, bank_account_id, _ = await create_bank_profile(connection)
            await connection.execute(
                """
                UPDATE organization_memberships
                   SET is_active = FALSE
                 WHERE organization_id = $1 AND user_id = $2
                """,
                organization_id,
                actor_id,
            )
            with pytest.raises(asyncpg.CheckViolationError):
                async with connection.transaction():
                    await insert_import(
                        connection,
                        organization_id=organization_id,
                        actor_id=actor_id,
                        bank_account_id=bank_account_id,
                        import_id=f"bank-import-{uuid4().hex}",
                        idempotency_key=f"bank-key-{uuid4().hex}",
                    )
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_import_lines_must_match_the_bank_account_and_source_transaction():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            organization_id, actor_id, first_account_id, _ = await create_bank_profile(connection)
            _, _, second_account_id, _ = await create_bank_profile(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
            )
            first_import_id = f"bank-import-{uuid4().hex}"
            second_import_id = f"bank-import-{uuid4().hex}"
            await insert_import(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
                bank_account_id=first_account_id,
                import_id=first_import_id,
                idempotency_key=f"key-{uuid4().hex}",
            )
            await insert_import(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
                bank_account_id=second_account_id,
                import_id=second_import_id,
                idempotency_key=f"key-{uuid4().hex}",
            )
            first_transaction_id = f"bank-tx-{uuid4().hex}"
            second_transaction_id = f"bank-tx-{uuid4().hex}"
            first_hash = "b" * 64
            second_hash = "c" * 64
            await insert_transaction(
                connection,
                organization_id=organization_id,
                bank_account_id=first_account_id,
                import_id=first_import_id,
                transaction_id=first_transaction_id,
                external_id="EXT-FIRST",
                row_hash=first_hash,
            )
            await insert_transaction(
                connection,
                organization_id=organization_id,
                bank_account_id=second_account_id,
                import_id=second_import_id,
                transaction_id=second_transaction_id,
                external_id="EXT-SECOND",
                row_hash=second_hash,
            )
            await insert_line(
                connection,
                organization_id=organization_id,
                import_id=first_import_id,
                line_id=f"bank-line-{uuid4().hex}",
                transaction_id=first_transaction_id,
                external_id="EXT-FIRST",
                row_hash=first_hash,
            )
            await insert_line(
                connection,
                organization_id=organization_id,
                import_id=second_import_id,
                line_id=f"bank-line-{uuid4().hex}",
                transaction_id=second_transaction_id,
                external_id="EXT-SECOND",
                row_hash=second_hash,
            )

            with pytest.raises(asyncpg.CheckViolationError):
                async with connection.transaction():
                    await insert_line(
                        connection,
                        organization_id=organization_id,
                        import_id=first_import_id,
                        line_id=f"bank-line-{uuid4().hex}",
                        transaction_id=second_transaction_id,
                        external_id="EXT-SECOND",
                        row_hash=second_hash,
                        line_number=3,
                        status="DUPLICATE",
                    )
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_bank_statement_source_records_are_append_only_and_counts_are_verified():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            organization_id, actor_id, bank_account_id, _ = await create_bank_profile(connection)
            import_id = f"bank-import-{uuid4().hex}"
            transaction_id = f"bank-tx-{uuid4().hex}"
            line_id = f"bank-line-{uuid4().hex}"
            row_hash = "d" * 64
            await insert_import(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                idempotency_key=f"key-{uuid4().hex}",
            )
            await insert_transaction(
                connection,
                organization_id=organization_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                transaction_id=transaction_id,
                external_id="EXT-IMMUTABLE",
                row_hash=row_hash,
            )
            await insert_line(
                connection,
                organization_id=organization_id,
                import_id=import_id,
                line_id=line_id,
                transaction_id=transaction_id,
                external_id="EXT-IMMUTABLE",
                row_hash=row_hash,
            )

            with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                async with connection.transaction():
                    await connection.execute(
                        "UPDATE bank_transactions SET description = 'changed' WHERE id = $1",
                        transaction_id,
                    )
            with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                async with connection.transaction():
                    await connection.execute(
                        "DELETE FROM bank_statement_imports WHERE id = $1",
                        import_id,
                    )
            with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                async with connection.transaction():
                    await connection.execute(
                        "UPDATE bank_statement_import_lines SET status = 'DUPLICATE' WHERE id = $1",
                        line_id,
                    )
            with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                async with connection.transaction():
                    await connection.execute(
                        "UPDATE treasury_bank_accounts SET currency_code = 'USD' WHERE id = $1",
                        bank_account_id,
                    )

            incomplete_import_id = f"bank-import-{uuid4().hex}"
            await insert_import(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
                bank_account_id=bank_account_id,
                import_id=incomplete_import_id,
                idempotency_key=f"key-{uuid4().hex}",
                row_count=2,
                imported_count=2,
                duplicate_count=0,
            )
            with pytest.raises(asyncpg.CheckViolationError):
                async with connection.transaction():
                    await connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_bank_statement_import_cannot_cross_tenant_bank_profiles():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            first_org, first_actor, _, _ = await create_bank_profile(connection)
            _, _, second_bank_account, _ = await create_bank_profile(connection)
            with pytest.raises(asyncpg.CheckViolationError):
                async with connection.transaction():
                    await insert_import(
                        connection,
                        organization_id=first_org,
                        actor_id=first_actor,
                        bank_account_id=second_bank_account,
                        import_id=f"bank-import-{uuid4().hex}",
                        idempotency_key=f"bank-key-{uuid4().hex}",
                    )
    finally:
        await connection.close()



@pytest.mark.asyncio
async def test_treasury_source_tables_reject_truncate_and_runtime_lacks_truncate_grants():
    connection = await connect_postgres_cleanup()
    if connection is None:
        pytest.skip("Privileged PostgreSQL integration credentials are not configured")
    try:
        async with rollback_transaction(connection):
            organization_id, actor_id, bank_account_id, _ = await create_bank_profile(
                connection
            )
            import_id = f"bank-import-truncate-{uuid4().hex}"
            transaction_id = f"bank-transaction-truncate-{uuid4().hex}"
            line_id = f"bank-line-truncate-{uuid4().hex}"
            row_hash = "e" * 64

            await insert_import(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                idempotency_key=f"truncate-key-{uuid4().hex}",
            )
            await insert_transaction(
                connection,
                organization_id=organization_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                transaction_id=transaction_id,
                external_id="EXT-TRUNCATE-GUARD",
                row_hash=row_hash,
            )
            await insert_line(
                connection,
                organization_id=organization_id,
                import_id=import_id,
                line_id=line_id,
                transaction_id=transaction_id,
                external_id="EXT-TRUNCATE-GUARD",
                row_hash=row_hash,
            )
            await connection.execute("SET CONSTRAINTS ALL IMMEDIATE")

            runtime_role = os.getenv("POSTGRES_USER", "fip_user")
            protected_tables = (
                "treasury_bank_accounts",
                "bank_statement_imports",
                "bank_transactions",
                "bank_statement_import_lines",
            )
            for table_name in protected_tables:
                has_truncate = await connection.fetchval(
                    "SELECT has_table_privilege($1, $2, 'TRUNCATE')",
                    runtime_role,
                    f"public.{table_name}",
                )
                assert has_truncate is False, (
                    f"configured runtime role still has TRUNCATE on {table_name}"
                )

                with pytest.raises(asyncpg.ObjectNotInPrerequisiteStateError):
                    async with connection.transaction():
                        await connection.execute(
                            f"TRUNCATE TABLE public.{table_name} CASCADE"
                        )

            assert await connection.fetchval(
                "SELECT count(*) FROM bank_statement_imports WHERE organization_id = $1 AND id = $2",
                organization_id,
                import_id,
            ) == 1
            assert await connection.fetchval(
                "SELECT count(*) FROM bank_transactions WHERE organization_id = $1 AND id = $2",
                organization_id,
                transaction_id,
            ) == 1
            assert await connection.fetchval(
                "SELECT count(*) FROM bank_statement_import_lines WHERE organization_id = $1 AND id = $2",
                organization_id,
                line_id,
            ) == 1
            assert await connection.fetchval(
                "SELECT count(*) FROM treasury_bank_accounts WHERE organization_id = $1 AND id = $2",
                organization_id,
                bank_account_id,
            ) == 1
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_original_statement_source_is_persisted_and_database_immutable():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            organization_id, actor_id, bank_account_id, _ = await create_bank_profile(
                connection
            )
            import_id = f"bank-import-source-{uuid4().hex}"
            transaction_id = f"bank-transaction-source-{uuid4().hex}"
            line_id = f"bank-line-source-{uuid4().hex}"
            external_id = f"bank-source-{uuid4().hex}"
            row_hash = "b" * 64
            source_content = (
                b"external_id,transaction_date,value_date,amount,description,reference\n"
                b"BANK-SOURCE-1,2026-11-28,,125.00,Statement movement,REF-1\n"
            )
            source_hash = hashlib.sha256(source_content).hexdigest()

            await insert_import(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                idempotency_key=f"source-key-{uuid4().hex}",
                source_content=source_content,
                source_size_bytes=len(source_content),
                content_hash=source_hash,
            )
            await insert_transaction(
                connection,
                organization_id=organization_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                transaction_id=transaction_id,
                external_id=external_id,
                row_hash=row_hash,
            )
            await insert_line(
                connection,
                organization_id=organization_id,
                import_id=import_id,
                line_id=line_id,
                transaction_id=transaction_id,
                external_id=external_id,
                row_hash=row_hash,
            )
            await connection.execute("SET CONSTRAINTS ALL IMMEDIATE")

            stored_content = await connection.fetchval(
                "SELECT source_content FROM bank_statement_imports WHERE organization_id = $1 AND id = $2",
                organization_id,
                import_id,
            )
            stored_hash = await connection.fetchval(
                "SELECT content_hash FROM bank_statement_imports WHERE organization_id = $1 AND id = $2",
                organization_id,
                import_id,
            )
            assert bytes(stored_content) == source_content
            assert stored_hash == source_hash
            stored_size = await connection.fetchval(
                "SELECT source_size_bytes FROM bank_statement_imports WHERE organization_id = $1 AND id = $2",
                organization_id,
                import_id,
            )
            assert stored_size == len(source_content)

            with pytest.raises(asyncpg.CheckViolationError):
                async with connection.transaction():
                    await insert_import(
                        connection,
                        organization_id=organization_id,
                        actor_id=actor_id,
                        bank_account_id=bank_account_id,
                        import_id=f"bank-import-invalid-source-{uuid4().hex}",
                        idempotency_key=f"invalid-source-key-{uuid4().hex}",
                        source_content=source_content,
                        source_size_bytes=len(source_content) + 1,
                        content_hash=source_hash,
                    )

            with pytest.raises(asyncpg.PostgresError):
                await connection.execute(
                    "UPDATE bank_statement_imports SET source_content = $1 WHERE organization_id = $2 AND id = $3",
                    b"tampered",
                    organization_id,
                    import_id,
                )
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_postgres_enforces_csv_v2_running_balance_continuity():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            organization_id, actor_id, bank_account_id, _ = await create_bank_profile(connection)
            import_id = f"bank-v2-valid-{uuid4().hex}"
            transaction_id = f"bank-v2-transaction-{uuid4().hex}"
            external_id = f"bank-v2-external-{uuid4().hex}"
            row_hash = "c" * 64

            await insert_import(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                idempotency_key=f"bank-v2-key-{uuid4().hex}",
                format_version="CSV_V2",
                opening_balance="100.00",
                closing_balance="125.00",
            )
            await insert_transaction(
                connection,
                organization_id=organization_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                transaction_id=transaction_id,
                external_id=external_id,
                row_hash=row_hash,
                amount="25.00",
                running_balance="125.00",
            )
            await insert_line(
                connection,
                organization_id=organization_id,
                import_id=import_id,
                line_id=f"bank-v2-line-{uuid4().hex}",
                transaction_id=transaction_id,
                external_id=external_id,
                row_hash=row_hash,
                line_number=3,
            )
            await connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
            stored = await connection.fetchrow(
                "SELECT opening_balance, closing_balance FROM bank_statement_imports WHERE id = $1",
                import_id,
            )
            assert str(stored["opening_balance"]) == "100.00"
            assert str(stored["closing_balance"]) == "125.00"
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_postgres_rejects_csv_v2_running_balance_gap():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            organization_id, actor_id, bank_account_id, _ = await create_bank_profile(connection)
            import_id = f"bank-v2-invalid-{uuid4().hex}"
            transaction_id = f"bank-v2-invalid-transaction-{uuid4().hex}"
            external_id = f"bank-v2-invalid-external-{uuid4().hex}"
            row_hash = "d" * 64

            await insert_import(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                idempotency_key=f"bank-v2-invalid-key-{uuid4().hex}",
                format_version="CSV_V2",
                opening_balance="100.00",
                closing_balance="125.00",
            )
            await insert_transaction(
                connection,
                organization_id=organization_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                transaction_id=transaction_id,
                external_id=external_id,
                row_hash=row_hash,
                amount="25.00",
                running_balance="124.00",
            )
            await insert_line(
                connection,
                organization_id=organization_id,
                import_id=import_id,
                line_id=f"bank-v2-invalid-line-{uuid4().hex}",
                transaction_id=transaction_id,
                external_id=external_id,
                row_hash=row_hash,
                line_number=3,
            )
            with pytest.raises(asyncpg.PostgresError):
                await connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_postgres_rejects_v2_import_without_balance_metadata():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            organization_id, actor_id, bank_account_id, _ = await create_bank_profile(connection)
            with pytest.raises(asyncpg.PostgresError):
                await insert_import(
                    connection,
                    organization_id=organization_id,
                    actor_id=actor_id,
                    bank_account_id=bank_account_id,
                    import_id=f"bank-v2-missing-balances-{uuid4().hex}",
                    idempotency_key=f"bank-v2-missing-key-{uuid4().hex}",
                    format_version="CSV_V2",
                )
    finally:
        await connection.close()


@pytest.mark.asyncio
async def test_postgres_rejects_running_balance_on_csv_v1_transaction():
    connection = await connect_postgres()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        async with rollback_transaction(connection):
            organization_id, actor_id, bank_account_id, _ = await create_bank_profile(connection)
            import_id = f"bank-v1-running-{uuid4().hex}"
            await insert_import(
                connection,
                organization_id=organization_id,
                actor_id=actor_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                idempotency_key=f"bank-v1-running-key-{uuid4().hex}",
            )
            with pytest.raises(asyncpg.PostgresError):
                await insert_transaction(
                    connection,
                    organization_id=organization_id,
                    bank_account_id=bank_account_id,
                    import_id=import_id,
                    transaction_id=f"bank-v1-running-transaction-{uuid4().hex}",
                    external_id=f"bank-v1-running-external-{uuid4().hex}",
                    row_hash="e" * 64,
                    running_balance="125.00",
                )
    finally:
        await connection.close()
