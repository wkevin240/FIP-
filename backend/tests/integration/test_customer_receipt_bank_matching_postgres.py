"""PostgreSQL contract tests for bank-to-customer-receipt candidate previews.

All rows are created inside one transaction and rolled back. The suite exercises
the real SQLAlchemy repository/service against PostgreSQL, not SQLite substitutes.
"""

import hashlib
import os
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.services.treasury.customer_receipt_matching_service import (
    CustomerReceiptBankMatchingService,
)


@asynccontextmanager
async def postgres_session():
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
            async with AsyncSession(
                bind=connection,
                expire_on_commit=False,
                autoflush=False,
            ) as session:
                try:
                    yield session
                finally:
                    await session.rollback()
    finally:
        await engine.dispose()


async def create_bank_context(
    session: AsyncSession,
    suffix: str,
    *,
    reference: str | None = None,
    amount: Decimal = Decimal("125.00"),
    transaction_date: date = date(2026, 11, 28),
) -> dict[str, str]:
    organization_id = f"match-org-{suffix}"
    actor_id = f"match-user-{suffix}"
    ledger_account_id = f"match-ledger-{suffix}"
    customer_id = f"match-customer-{suffix}"
    bank_account_id = f"match-bank-{suffix}"

    await session.execute(
        text(
            "INSERT INTO organizations (id, name, is_active) "
            "VALUES (:id, :name, TRUE)"
        ),
        {"id": organization_id, "name": organization_id},
    )
    await session.execute(
        text(
            """
            INSERT INTO users (
                id, email, full_name, hashed_password, is_active, is_superuser
            ) VALUES (
                :id, :email, 'Receipt matching integration actor',
                'not-a-real-password-hash', TRUE, FALSE
            )
            """
        ),
        {"id": actor_id, "email": f"{actor_id}@example.invalid"},
    )
    await session.execute(
        text(
            """
            INSERT INTO organization_memberships (
                id, user_id, organization_id, role, is_active
            ) VALUES (:id, :user_id, :organization_id, 'ACCOUNTANT', TRUE)
            """
        ),
        {
            "id": f"match-membership-{suffix}",
            "user_id": actor_id,
            "organization_id": organization_id,
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO accounts (
                id, organization_id, code, name, is_active,
                account_type, level, path
            ) VALUES (
                :id, :organization_id, :code, 'Bank ledger account',
                TRUE, 'ASSET', 1, '/BANK/'
            )
            """
        ),
        {
            "id": ledger_account_id,
            "organization_id": organization_id,
            "code": f"B{suffix[:12].upper()}",
        },
    )
    await session.execute(
        text(
            """
            INSERT INTO customers (
                id, organization_id, code, legal_name, is_active,
                created_by, updated_by
            ) VALUES (
                :id, :organization_id, :code, 'Receipt matching customer',
                TRUE, :actor_id, :actor_id
            )
            """
        ),
        {
            "id": customer_id,
            "organization_id": organization_id,
            "code": f"C{suffix[:12].upper()}",
            "actor_id": actor_id,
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
                'Operating account', 'XAF', TRUE, :actor_id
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

    context = {
        "organization_id": organization_id,
        "actor_id": actor_id,
        "customer_id": customer_id,
        "bank_account_id": bank_account_id,
    }
    await add_bank_movement(
        session,
        context,
        suffix=f"{suffix}-initial",
        reference=reference,
        amount=amount,
        transaction_date=transaction_date,
    )
    return context


async def add_bank_movement(
    session: AsyncSession,
    context: dict[str, str],
    *,
    suffix: str,
    reference: str | None,
    amount: Decimal,
    transaction_date: date,
) -> str:
    import_id = f"match-import-{suffix}"
    transaction_id = f"match-transaction-{suffix}"
    external_id = f"BANK-{suffix}"
    source_content = b"source"
    content_hash = hashlib.sha256(source_content).hexdigest()
    row_hash = hashlib.sha256(external_id.encode("utf-8")).hexdigest()

    await session.execute(
        text(
            """
            INSERT INTO bank_statement_imports (
                id, organization_id, treasury_bank_account_id,
                imported_by_user_id, idempotency_key, content_hash,
                source_filename, source_content, source_size_bytes,
                format_version, row_count, imported_count, duplicate_count, status
            ) VALUES (
                :id, :organization_id, :bank_account_id, :actor_id,
                :idempotency_key, :content_hash, 'statement.csv',
                :source_content, :source_size_bytes, 'CSV_V1',
                1, 1, 0, 'COMPLETED'
            )
            """
        ),
        {
            "id": import_id,
            "organization_id": context["organization_id"],
            "bank_account_id": context["bank_account_id"],
            "actor_id": context["actor_id"],
            "idempotency_key": f"key-{suffix}",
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
                :transaction_date, NULL, :amount, 'Customer collection',
                :reference, :external_id, :row_hash
            )
            """
        ),
        {
            "id": transaction_id,
            "organization_id": context["organization_id"],
            "bank_account_id": context["bank_account_id"],
            "import_id": import_id,
            "transaction_date": transaction_date,
            "amount": amount,
            "reference": reference,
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
            "id": f"match-line-{suffix}",
            "organization_id": context["organization_id"],
            "import_id": import_id,
            "external_id": external_id,
            "transaction_id": transaction_id,
            "row_hash": row_hash,
        },
    )
    return transaction_id


async def add_receipt(
    session: AsyncSession,
    context: dict[str, str],
    *,
    suffix: str,
    receipt_number: str,
    amount: Decimal = Decimal("125.00"),
    receipt_date: date = date(2026, 11, 28),
    currency_code: str = "XAF",
) -> str:
    receipt_id = f"match-receipt-{suffix}"
    await session.execute(
        text(
            """
            INSERT INTO customer_receipts (
                id, organization_id, customer_id, receipt_number,
                receipt_date, currency_code, amount, created_by
            ) VALUES (
                :id, :organization_id, :customer_id, :receipt_number,
                :receipt_date, :currency_code, :amount, :actor_id
            )
            """
        ),
        {
            "id": receipt_id,
            "organization_id": context["organization_id"],
            "customer_id": context["customer_id"],
            "receipt_number": receipt_number,
            "receipt_date": receipt_date,
            "currency_code": currency_code,
            "amount": amount,
            "actor_id": context["actor_id"],
        },
    )
    return receipt_id


@pytest.mark.asyncio
async def test_postgres_preview_is_tenant_scoped_and_uses_exact_numeric_date():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix_a = uuid4().hex
        suffix_b = uuid4().hex
        tenant_a = await create_bank_context(session, suffix_a)
        tenant_b = await create_bank_context(session, suffix_b)
        receipt_a = await add_receipt(
            session,
            tenant_a,
            suffix="tenant-a",
            receipt_number="RCPT-TENANT-A",
        )
        foreign_receipt = await add_receipt(
            session,
            tenant_b,
            suffix="tenant-b",
            receipt_number="RCPT-TENANT-B",
        )
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

        transaction_id = f"match-transaction-{suffix_a}-initial"
        result = await CustomerReceiptBankMatchingService(session).preview(
            tenant_a["organization_id"],
            tenant_a["bank_account_id"],
            transaction_id,
        )

        assert result.status == "CANDIDATE_FOUND"
        assert result.candidate_count == 1
        assert [candidate.receipt_id for candidate in result.candidates] == [receipt_a]
        assert foreign_receipt not in {candidate.receipt_id for candidate in result.candidates}
        assert result.candidates[0].amount_difference == Decimal("0.00")
        assert result.candidates[0].date_difference_days == 0
        assert result.automatic_match_created is False

        index_name = await session.scalar(
            text("SELECT to_regclass('public.ix_customer_receipts_org_currency_date_amount')")
        )
        assert index_name == "ix_customer_receipts_org_currency_date_amount"


@pytest.mark.asyncio
async def test_postgres_preview_exposes_exact_reference_conflicts_without_confirming():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(
            session,
            suffix,
            reference="RCPT-REFERENCE-CONFLICT",
        )
        receipt_id = await add_receipt(
            session,
            context,
            suffix="reference-conflict",
            receipt_number="RCPT-REFERENCE-CONFLICT",
            amount=Decimal("120.00"),
            receipt_date=date(2026, 11, 27),
            currency_code="USD",
        )
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

        result = await CustomerReceiptBankMatchingService(session).preview(
            context["organization_id"],
            context["bank_account_id"],
            f"match-transaction-{suffix}-initial",
        )

        assert result.status == "REFERENCE_CONFLICT"
        assert result.candidate_count == 1
        candidate = result.candidates[0]
        assert candidate.receipt_id == receipt_id
        assert candidate.reference_match is True
        assert candidate.amount_difference == Decimal("-5.00")
        assert candidate.date_difference_days == -1
        assert candidate.currency_match is False
        assert {
            "RECEIPT_AMOUNT_DIFFERENCE",
            "RECEIPT_DATE_DIFFERENCE",
            "RECEIPT_CURRENCY_MISMATCH",
        }.issubset(set(result.blockers))
        assert result.automatic_match_created is False


@pytest.mark.asyncio
async def test_postgres_preview_marks_competing_movements_and_truncated_candidates_ambiguous():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        await add_receipt(
            session,
            context,
            suffix="candidate-one",
            receipt_number="RCPT-CANDIDATE-ONE",
        )
        await add_receipt(
            session,
            context,
            suffix="candidate-two",
            receipt_number="RCPT-CANDIDATE-TWO",
        )
        await add_bank_movement(
            session,
            context,
            suffix=f"{suffix}-competing",
            reference=None,
            amount=Decimal("125.00"),
            transaction_date=date(2026, 11, 28),
        )
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

        result = await CustomerReceiptBankMatchingService(session).preview(
            context["organization_id"],
            context["bank_account_id"],
            f"match-transaction-{suffix}-initial",
            limit=1,
        )

        assert result.status == "AMBIGUOUS"
        assert result.candidate_count == 1
        assert result.candidates_truncated is True
        assert result.competing_bank_transaction_count == 1
        assert "CUSTOMER_RECEIPT_CANDIDATES_TRUNCATED" in result.blockers
        assert "COMPETING_BANK_MOVEMENTS" in result.blockers
        assert result.automatic_match_created is False
