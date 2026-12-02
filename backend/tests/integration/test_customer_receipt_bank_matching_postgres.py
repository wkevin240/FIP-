"""PostgreSQL contract tests for bank-to-customer-receipt candidate previews.

All rows are created inside one transaction and rolled back. The suite exercises
the real SQLAlchemy repository/service against PostgreSQL, not SQLite substitutes.
"""

import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.services.treasury.customer_receipt_matching_service import (
    CustomerReceiptBankMatchingService,
)
from app.services.treasury.customer_receipt_reconciliation_service import (
    CustomerReceiptReconciliationService,
)
from app.schemas.accounting.journal_entry import (
    JournalEntryCreate,
    JournalEntryLineCreate,
    JournalEntryReverse,
    JournalEntryReversalDecision,
)
from app.services.accounting.journal_entry_service import JournalEntryService
from app.services.treasury.customer_receipt_ledger_link_service import (
    CustomerReceiptLedgerLinkService,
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


async def create_bank_context(
    session: AsyncSession,
    suffix: str,
    *,
    reference: str | None = None,
    amount: Decimal = Decimal("125.00"),
    transaction_date: date = date(2026, 11, 28),
    source_content: bytes | None = b"source",
    source_content_hash: str | None = None,
    include_source_line: bool = True,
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
        source_content=source_content,
        source_content_hash=source_content_hash,
        include_source_line=include_source_line,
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
    source_content: bytes | None = b"source",
    source_content_hash: str | None = None,
    include_source_line: bool = True,
) -> str:
    import_id = f"match-import-{suffix}"
    transaction_id = f"match-transaction-{suffix}"
    external_id = f"BANK-{suffix}"
    content_hash = source_content_hash or hashlib.sha256(
        source_content if source_content is not None else b"source"
    ).hexdigest()
    source_size_bytes = len(source_content) if source_content is not None else None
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
            "source_size_bytes": source_size_bytes,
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
    if include_source_line:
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
        assert result.source_sha256_verified is True
        assert result.source_line_available is True
        assert result.source_line_number == 2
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



async def add_matching_actor(
    session: AsyncSession,
    organization_id: str,
    suffix: str,
    *,
    role: str = "MANAGER",
) -> str:
    actor_id = f"match-{role.lower()}-{suffix}"
    await session.execute(
        text(
            """
            INSERT INTO users (
                id, email, full_name, hashed_password, is_active, is_superuser
            ) VALUES (
                :id, :email, 'Reconciliation decision actor',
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
            ) VALUES (:id, :user_id, :organization_id, :role, TRUE)
            """
        ),
        {
            "id": f"match-membership-{actor_id}",
            "user_id": actor_id,
            "organization_id": organization_id,
            "role": role,
        },
    )
    return actor_id


async def create_secondary_bank_context(
    session: AsyncSession,
    context: dict[str, str],
    suffix: str,
) -> dict[str, str]:
    ledger_account_id = f"match-ledger-secondary-{suffix}"
    bank_account_id = f"match-bank-secondary-{suffix}"
    await session.execute(
        text(
            """
            INSERT INTO accounts (
                id, organization_id, code, name, is_active,
                account_type, level, path
            ) VALUES (
                :id, :organization_id, :code, 'Secondary bank ledger account',
                TRUE, 'ASSET', 1, '/BANK/SECONDARY/'
            )
            """
        ),
        {
            "id": ledger_account_id,
            "organization_id": context["organization_id"],
            "code": f"BS{suffix[:10].upper()}",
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
                'Secondary operating account', 'XAF', TRUE, :actor_id
            )
            """
        ),
        {
            "id": bank_account_id,
            "organization_id": context["organization_id"],
            "ledger_account_id": ledger_account_id,
            "actor_id": context["actor_id"],
        },
    )
    return {**context, "bank_account_id": bank_account_id}


async def insert_raw_reconciliation_event(
    session: AsyncSession,
    *,
    event_id: str,
    organization_id: str,
    transaction_id: str,
    receipt_id: str,
    actor_id: str,
    idempotency_key: str,
    event_type: str = "PROPOSED",
    event_sequence: int = 1,
    previous_event_id: str | None = None,
    reason: str | None = None,
    matching_basis: str | None = "AMOUNT_DATE",
    evidence_json: str | None = '{"origin":"postgresql-integration"}',
) -> None:
    await session.execute(
        text(
            """
            INSERT INTO bank_reconciliation_events (
                id, organization_id, bank_transaction_id, receipt_id,
                event_sequence, event_type, previous_event_id, actor_id,
                idempotency_key, occurred_at, reason, matching_basis, evidence_json
            ) VALUES (
                :id, :organization_id, :transaction_id, :receipt_id,
                :event_sequence, :event_type, :previous_event_id, :actor_id,
                :idempotency_key, :occurred_at, :reason, :matching_basis, :evidence_json
            )
            """
        ),
        {
            "id": event_id,
            "organization_id": organization_id,
            "transaction_id": transaction_id,
            "receipt_id": receipt_id,
            "event_sequence": event_sequence,
            "event_type": event_type,
            "previous_event_id": previous_event_id,
            "actor_id": actor_id,
            "idempotency_key": idempotency_key,
            "occurred_at": datetime.now(timezone.utc),
            "reason": reason,
            "matching_basis": matching_basis,
            "evidence_json": evidence_json,
        },
    )




@pytest.mark.asyncio
async def test_postgres_customer_preview_and_proposal_require_verified_source_evidence():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        cases = (
            (
                "missing-bytes",
                {"source_content": None},
                "ORIGINAL_BANK_STATEMENT_SOURCE_UNAVAILABLE",
            ),
            (
                "hash-mismatch",
                {"source_content_hash": "0" * 64},
                "ORIGINAL_BANK_STATEMENT_SOURCE_HASH_MISMATCH",
            ),
            (
                "missing-line",
                {"include_source_line": False},
                "ORIGINAL_BANK_STATEMENT_SOURCE_LINE_UNAVAILABLE",
            ),
        )
        for suffix, source_options, expected_blocker in cases:
            unique_suffix = f"{suffix}-{uuid4().hex}"
            context = await create_bank_context(
                session,
                unique_suffix,
                **source_options,
            )
            receipt_id = await add_receipt(
                session,
                context,
                suffix=unique_suffix,
                receipt_number=f"RCPT-{uuid4().hex[:12].upper()}",
            )
            transaction_id = f"match-transaction-{unique_suffix}-initial"
            preview = await CustomerReceiptBankMatchingService(session).preview(
                context["organization_id"],
                context["bank_account_id"],
                transaction_id,
            )

            assert preview.status == "EVIDENCE_INCOMPLETE"
            assert expected_blocker in preview.blockers
            assert preview.automatic_match_created is False

            with pytest.raises(HTTPException) as proposal_error:
                await CustomerReceiptReconciliationService(session).propose(
                    context["organization_id"],
                    context["actor_id"],
                    context["bank_account_id"],
                    transaction_id,
                    receipt_id,
                    f"evidence-gate-{unique_suffix}",
                )
            assert proposal_error.value.status_code == 409

            event_count = await session.scalar(
                text(
                    "SELECT COUNT(*) FROM bank_reconciliation_events "
                    "WHERE organization_id = :organization_id "
                    "AND bank_transaction_id = :transaction_id"
                ),
                {
                    "organization_id": context["organization_id"],
                    "transaction_id": transaction_id,
                },
            )
            assert event_count == 0


@pytest.mark.asyncio
async def test_postgres_customer_reconciliation_guard_rejects_incomplete_source():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        cases = (
            ("missing-bytes", {"source_content": None}),
            ("hash-mismatch", {"source_content_hash": "0" * 64}),
            ("missing-line", {"include_source_line": False}),
            ("missing-evidence-snapshot", {}),
        )
        for suffix, source_options in cases:
            unique_suffix = f"raw-{suffix}-{uuid4().hex}"
            context = await create_bank_context(
                session,
                unique_suffix,
                **source_options,
            )
            receipt_id = await add_receipt(
                session,
                context,
                suffix=unique_suffix,
                receipt_number=f"RCPT-RAW-{uuid4().hex[:10].upper()}",
            )
            transaction_id = f"match-transaction-{unique_suffix}-initial"
            with pytest.raises(DBAPIError) as rejected:
                async with session.begin_nested():
                    await insert_raw_reconciliation_event(
                        session,
                        event_id=f"raw-event-{uuid4().hex}",
                        organization_id=context["organization_id"],
                        transaction_id=transaction_id,
                        receipt_id=receipt_id,
                        actor_id=context["actor_id"],
                        idempotency_key=f"raw-event-key-{uuid4().hex}",
                    )
            assert getattr(rejected.value.orig, "sqlstate", None) == "23514"


@pytest.mark.asyncio
async def test_postgres_customer_reconciliation_guard_rejects_forged_source_and_receipt_snapshots():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = f"snapshot-{uuid4().hex}"
        context = await create_bank_context(session, suffix)
        receipt_id = await add_receipt(
            session,
            context,
            suffix=suffix,
            receipt_number=f"RCPT-SNAPSHOT-{uuid4().hex[:10].upper()}",
        )
        transaction_id = f"match-transaction-{suffix}-initial"
        preview = await CustomerReceiptBankMatchingService(session).preview(
            context["organization_id"],
            context["bank_account_id"],
            transaction_id,
        )
        assert preview.status == "CANDIDATE_FOUND"
        assert preview.candidate_count == 1
        candidate = preview.candidates[0]
        assert candidate.match_basis == "AMOUNT_DATE"

        valid_evidence = {
            "bank": {
                "transaction_id": preview.bank_transaction_id,
                "source_import_id": preview.source_import_id,
                "source_format_version": preview.source_format_version,
                "source_content_hash": preview.source_content_hash,
                "source_available": preview.source_available,
                "source_line_number": preview.source_line_number,
                "source_row_hash": preview.source_row_hash,
                "source_line_status": preview.source_line_status,
                "transaction_date": preview.transaction_date.isoformat(),
                "amount": str(preview.bank_amount),
                "currency_code": preview.currency_code,
                "external_id": preview.external_id,
                "reference": preview.reference,
            },
            "receipt": {
                "receipt_id": candidate.receipt_id,
                "receipt_number": candidate.receipt_number,
                "customer_id": candidate.customer_id,
                "receipt_date": candidate.receipt_date.isoformat(),
                "amount": str(candidate.amount),
                "currency_code": candidate.currency_code,
            },
            "verification": {
                "source_sha256_verified": preview.source_sha256_verified,
                "source_line_provenance_verified": preview.source_line_available,
            },
            "matching_policy": preview.matching_policy,
            "match_basis": candidate.match_basis,
        }

        mutations = (
            ("bank-amount", "bank", "amount", "999.00"),
            ("bank-date", "bank", "transaction_date", "2026-11-29"),
            ("bank-currency", "bank", "currency_code", "USD"),
            ("bank-reference", "bank", "reference", "FORGED-REFERENCE"),
            ("receipt-id", "receipt", "receipt_id", "other-receipt"),
            ("receipt-number", "receipt", "receipt_number", "RCPT-FORGED"),
            ("receipt-customer", "receipt", "customer_id", "other-customer"),
            ("receipt-date", "receipt", "receipt_date", "2026-11-29"),
            ("receipt-amount", "receipt", "amount", "999.00"),
            ("receipt-currency", "receipt", "currency_code", "USD"),
            ("match-basis", None, "match_basis", "REFERENCE_AMOUNT_DATE"),
        )
        for case_name, section, field, value in mutations:
            evidence = json.loads(json.dumps(valid_evidence))
            if section is None:
                evidence[field] = value
            else:
                evidence[section][field] = value

            with pytest.raises(DBAPIError) as rejected:
                async with session.begin_nested():
                    await insert_raw_reconciliation_event(
                        session,
                        event_id=f"snapshot-event-{uuid4().hex}",
                        organization_id=context["organization_id"],
                        transaction_id=transaction_id,
                        receipt_id=receipt_id,
                        actor_id=context["actor_id"],
                        idempotency_key=f"snapshot-key-{case_name}-{uuid4().hex}",
                        matching_basis=candidate.match_basis,
                        evidence_json=json.dumps(
                            evidence,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    )
            assert getattr(rejected.value.orig, "sqlstate", None) == "23514"
            assert "evidence snapshot does not match" in str(rejected.value.orig).lower()

        forged_basis = json.loads(json.dumps(valid_evidence))
        forged_basis["match_basis"] = "REFERENCE_AMOUNT_DATE"
        with pytest.raises(DBAPIError) as basis_rejected:
            async with session.begin_nested():
                await insert_raw_reconciliation_event(
                    session,
                    event_id=f"forged-basis-event-{uuid4().hex}",
                    organization_id=context["organization_id"],
                    transaction_id=transaction_id,
                    receipt_id=receipt_id,
                    actor_id=context["actor_id"],
                    idempotency_key=f"forged-basis-key-{uuid4().hex}",
                    matching_basis="REFERENCE_AMOUNT_DATE",
                    evidence_json=json.dumps(
                        forged_basis,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                )
        assert getattr(basis_rejected.value.orig, "sqlstate", None) == "23514"
        assert "matching basis does not match the source reference" in str(
            basis_rejected.value.orig
        ).lower()

        # A self-consistent snapshot is still rejected if the actual receipt
        # does not match the imported bank movement.
        mismatch_suffix = f"receipt-mismatch-{uuid4().hex}"
        mismatch_receipt_number = f"RCPT-MISMATCH-{uuid4().hex[:10].upper()}"
        mismatch_context = await create_bank_context(
            session,
            mismatch_suffix,
            reference=mismatch_receipt_number,
        )
        mismatch_receipt_id = await add_receipt(
            session,
            mismatch_context,
            suffix=mismatch_suffix,
            receipt_number=mismatch_receipt_number,
            amount=Decimal("126.00"),
        )
        mismatch_transaction_id = f"match-transaction-{mismatch_suffix}-initial"
        mismatch_preview = await CustomerReceiptBankMatchingService(session).preview(
            mismatch_context["organization_id"],
            mismatch_context["bank_account_id"],
            mismatch_transaction_id,
        )
        assert mismatch_preview.status == "REFERENCE_CONFLICT"
        mismatch_candidate = mismatch_preview.candidates[0]
        mismatch_evidence = {
            "bank": {
                "transaction_id": mismatch_preview.bank_transaction_id,
                "source_import_id": mismatch_preview.source_import_id,
                "source_format_version": mismatch_preview.source_format_version,
                "source_content_hash": mismatch_preview.source_content_hash,
                "source_available": mismatch_preview.source_available,
                "source_line_number": mismatch_preview.source_line_number,
                "source_row_hash": mismatch_preview.source_row_hash,
                "source_line_status": mismatch_preview.source_line_status,
                "transaction_date": mismatch_preview.transaction_date.isoformat(),
                "amount": str(mismatch_preview.bank_amount),
                "currency_code": mismatch_preview.currency_code,
                "external_id": mismatch_preview.external_id,
                "reference": mismatch_preview.reference,
            },
            "receipt": {
                "receipt_id": mismatch_candidate.receipt_id,
                "receipt_number": mismatch_candidate.receipt_number,
                "customer_id": mismatch_candidate.customer_id,
                "receipt_date": mismatch_candidate.receipt_date.isoformat(),
                "amount": str(mismatch_candidate.amount),
                "currency_code": mismatch_candidate.currency_code,
            },
            "verification": {
                "source_sha256_verified": mismatch_preview.source_sha256_verified,
                "source_line_provenance_verified": mismatch_preview.source_line_available,
            },
            "matching_policy": mismatch_preview.matching_policy,
            "match_basis": mismatch_candidate.match_basis,
        }
        with pytest.raises(DBAPIError) as mismatch_rejected:
            async with session.begin_nested():
                await insert_raw_reconciliation_event(
                    session,
                    event_id=f"receipt-mismatch-event-{uuid4().hex}",
                    organization_id=mismatch_context["organization_id"],
                    transaction_id=mismatch_transaction_id,
                    receipt_id=mismatch_receipt_id,
                    actor_id=mismatch_context["actor_id"],
                    idempotency_key=f"receipt-mismatch-key-{uuid4().hex}",
                    matching_basis=mismatch_candidate.match_basis,
                    evidence_json=json.dumps(
                        mismatch_evidence,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                )
        assert getattr(mismatch_rejected.value.orig, "sqlstate", None) == "23514"
        assert "does not exactly match the bank movement" in str(mismatch_rejected.value.orig).lower()


        # The positive reference-match path must remain valid at the database boundary.
        reference_suffix = f"reference-match-{uuid4().hex}"
        reference_receipt_number = f"RCPT-REFERENCE-{uuid4().hex[:10].upper()}"
        reference_context = await create_bank_context(
            session,
            reference_suffix,
            reference=reference_receipt_number,
        )
        reference_receipt_id = await add_receipt(
            session,
            reference_context,
            suffix=reference_suffix,
            receipt_number=reference_receipt_number,
        )
        reference_transaction_id = f"match-transaction-{reference_suffix}-initial"
        reference_preview = await CustomerReceiptBankMatchingService(session).preview(
            reference_context["organization_id"],
            reference_context["bank_account_id"],
            reference_transaction_id,
        )
        assert reference_preview.status == "CANDIDATE_FOUND"
        assert reference_preview.candidate_count == 1
        assert reference_preview.candidates[0].match_basis == "REFERENCE_AMOUNT_DATE"
        reference_proposal = await CustomerReceiptReconciliationService(session).propose(
            reference_context["organization_id"],
            reference_context["actor_id"],
            reference_context["bank_account_id"],
            reference_transaction_id,
            reference_receipt_id,
            f"reference-match-proposal-{reference_suffix}",
        )
        assert reference_proposal["event_type"] == "PROPOSED"
        assert reference_proposal["evidence"]["match_basis"] == "REFERENCE_AMOUNT_DATE"

@pytest.mark.asyncio
async def test_postgres_reconciliation_lifecycle_is_append_only_idempotent_and_audited():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        receipt_id = await add_receipt(
            session,
            context,
            suffix=f"{suffix}-lifecycle",
            receipt_number=f"RCPT-{suffix[:12].upper()}",
        )
        manager_id = await add_matching_actor(
            session,
            context["organization_id"],
            suffix,
        )
        transaction_id = f"match-transaction-{suffix}-initial"
        service = CustomerReceiptReconciliationService(session)

        proposal = await service.propose(
            context["organization_id"],
            context["actor_id"],
            context["bank_account_id"],
            transaction_id,
            receipt_id,
            "proposal-lifecycle-1",
        )
        repeated_proposal = await service.propose(
            context["organization_id"],
            context["actor_id"],
            context["bank_account_id"],
            transaction_id,
            receipt_id,
            "proposal-lifecycle-1",
        )
        assert proposal["event_type"] == "PROPOSED"
        assert proposal["evidence"]["bank"]["source_available"] is True
        assert proposal["evidence"]["bank"]["source_line_number"] == 2
        assert len(proposal["evidence"]["bank"]["source_row_hash"]) == 64
        assert proposal["evidence"]["verification"]["source_sha256_verified"] is True
        assert proposal["evidence"]["verification"]["source_line_provenance_verified"] is True
        assert repeated_proposal["id"] == proposal["id"]

        confirmation = await service.confirm(
            context["organization_id"],
            manager_id,
            context["bank_account_id"],
            transaction_id,
            proposal["id"],
            "confirm-lifecycle-1",
        )
        repeated_confirmation = await service.confirm(
            context["organization_id"],
            manager_id,
            context["bank_account_id"],
            transaction_id,
            proposal["id"],
            "confirm-lifecycle-1",
        )
        assert confirmation["event_type"] == "CONFIRMED"
        assert repeated_confirmation["id"] == confirmation["id"]

        reversal = await service.reverse(
            context["organization_id"],
            context["actor_id"],
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
            "reverse-lifecycle-1",
            "Correction after review of the supporting documents",
        )
        second_proposal = await service.propose(
            context["organization_id"],
            context["actor_id"],
            context["bank_account_id"],
            transaction_id,
            receipt_id,
            "proposal-lifecycle-2",
        )
        repeated_second_proposal = await service.propose(
            context["organization_id"],
            context["actor_id"],
            context["bank_account_id"],
            transaction_id,
            receipt_id,
            "proposal-lifecycle-2",
        )
        rejection = await service.reject(
            context["organization_id"],
            manager_id,
            context["bank_account_id"],
            transaction_id,
            second_proposal["id"],
            "reject-lifecycle-1",
            "Reference requires additional supporting evidence",
        )
        repeated_rejection = await service.reject(
            context["organization_id"],
            manager_id,
            context["bank_account_id"],
            transaction_id,
            second_proposal["id"],
            "reject-lifecycle-1",
            "Reference requires additional supporting evidence",
        )

        assert reversal["event_type"] == "REVERSED"
        assert repeated_second_proposal["id"] == second_proposal["id"]
        assert rejection["event_type"] == "REJECTED"
        assert repeated_rejection["id"] == rejection["id"]

        history = await service.history(
            context["organization_id"],
            context["bank_account_id"],
            transaction_id,
        )
        assert [event["event_sequence"] for event in history] == [1, 2, 3, 4, 5]
        assert [event["event_type"] for event in history] == [
            "PROPOSED",
            "CONFIRMED",
            "REVERSED",
            "PROPOSED",
            "REJECTED",
        ]
        assert history[1]["previous_event_id"] == history[0]["id"]
        assert history[2]["previous_event_id"] == history[1]["id"]
        assert history[3]["previous_event_id"] == history[2]["id"]
        assert history[4]["previous_event_id"] == history[3]["id"]

        audit_valid, audit_count = await AuditLogRepository(session).inspect_organization_chain(
            context["organization_id"]
        )
        assert audit_valid is True
        assert audit_count == 5

        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "UPDATE bank_reconciliation_events SET reason = 'tampered' WHERE id = :event_id"
                    ),
                    {"event_id": proposal["id"]},
                )
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text("DELETE FROM bank_reconciliation_events WHERE id = :event_id"),
                    {"event_id": proposal["id"]},
                )
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(text("TRUNCATE bank_reconciliation_events, bank_reconciliation_ledger_links"))


@pytest.mark.asyncio
async def test_postgres_reconciliation_enforces_maker_checker_and_one_active_receipt_match():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        receipt_id = await add_receipt(
            session,
            context,
            suffix=f"{suffix}-unique",
            receipt_number=f"RCPT-UNIQUE-{suffix[:8].upper()}",
        )
        manager_id = await add_matching_actor(session, context["organization_id"], suffix)
        transaction_id = f"match-transaction-{suffix}-initial"
        service = CustomerReceiptReconciliationService(session)

        proposal = await service.propose(
            context["organization_id"],
            context["actor_id"],
            context["bank_account_id"],
            transaction_id,
            receipt_id,
            "proposal-maker-checker",
        )
        with pytest.raises(HTTPException) as same_actor_error:
            await service.confirm(
                context["organization_id"],
                context["actor_id"],
                context["bank_account_id"],
                transaction_id,
                proposal["id"],
                "confirm-same-actor",
            )
        assert same_actor_error.value.status_code == 409

        confirmation = await service.confirm(
            context["organization_id"],
            manager_id,
            context["bank_account_id"],
            transaction_id,
            proposal["id"],
            "confirm-manager",
        )
        assert confirmation["event_type"] == "CONFIRMED"

        second_context = await create_secondary_bank_context(session, context, suffix)
        second_transaction_id = await add_bank_movement(
            session,
            second_context,
            suffix=f"{suffix}-secondary",
            reference=None,
            amount=Decimal("125.00"),
            transaction_date=date(2026, 11, 28),
        )
        second_proposal = await service.propose(
            context["organization_id"],
            context["actor_id"],
            second_context["bank_account_id"],
            second_transaction_id,
            receipt_id,
            "proposal-second-bank-account",
        )
        with pytest.raises(HTTPException) as duplicate_receipt_error:
            await service.confirm(
                context["organization_id"],
                manager_id,
                second_context["bank_account_id"],
                second_transaction_id,
                second_proposal["id"],
                "confirm-duplicate-receipt",
            )
        assert duplicate_receipt_error.value.status_code == 409


@pytest.mark.asyncio
async def test_postgres_reconciliation_rejects_cross_tenant_receipts_and_actors():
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
            suffix=f"{suffix_a}-tenant-a",
            receipt_number=f"RCPT-A-{suffix_a[:8].upper()}",
        )
        receipt_b = await add_receipt(
            session,
            tenant_b,
            suffix=f"{suffix_b}-tenant-b",
            receipt_number=f"RCPT-B-{suffix_b[:8].upper()}",
        )
        transaction_a = f"match-transaction-{suffix_a}-initial"

        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await insert_raw_reconciliation_event(
                    session,
                    event_id=f"cross-receipt-{suffix_a}",
                    organization_id=tenant_a["organization_id"],
                    transaction_id=transaction_a,
                    receipt_id=receipt_b,
                    actor_id=tenant_a["actor_id"],
                    idempotency_key="cross-tenant-receipt",
                )

        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await insert_raw_reconciliation_event(
                    session,
                    event_id=f"cross-actor-{suffix_a}",
                    organization_id=tenant_a["organization_id"],
                    transaction_id=transaction_a,
                    receipt_id=receipt_a,
                    actor_id=tenant_b["actor_id"],
                    idempotency_key="cross-tenant-actor",
                )



async def create_journal_entry_for_bank_receipt(
    session: AsyncSession,
    context: dict[str, str],
    suffix: str,
    *,
    amount: Decimal = Decimal("125.00"),
    post: bool = True,
) -> tuple[str, str | None]:
    fiscal_year_id = f"ledger-link-year-{context['organization_id']}"
    fiscal_period_id = f"ledger-link-period-{context['organization_id']}"
    counterpart_account_id = f"ledger-link-counterpart-{suffix}"
    bank_ledger_account_id = await session.scalar(
        text(
            "SELECT ledger_account_id FROM treasury_bank_accounts "
            "WHERE organization_id = :organization_id AND id = :bank_account_id"
        ),
        {
            "organization_id": context["organization_id"],
            "bank_account_id": context["bank_account_id"],
        },
    )

    existing_year_id = await session.scalar(
        text(
            "SELECT id FROM fiscal_years "
            "WHERE organization_id = :organization_id AND id = :id"
        ),
        {
            "organization_id": context["organization_id"],
            "id": fiscal_year_id,
        },
    )
    if existing_year_id is None:
        await session.execute(
            text(
                """
                INSERT INTO fiscal_years (
                    id, name, start_date, end_date, organization_id, status,
                    created_at, updated_at
                ) VALUES (
                    :id, 'FY-2026', '2026-01-01', '2026-12-31',
                    :organization_id, 'OPEN', NOW(), NOW()
                )
                """
            ),
            {
                "id": fiscal_year_id,
                "organization_id": context["organization_id"],
            },
        )
    existing_period_id = await session.scalar(
        text(
            "SELECT id FROM fiscal_periods "
            "WHERE organization_id = :organization_id AND id = :id"
        ),
        {
            "organization_id": context["organization_id"],
            "id": fiscal_period_id,
        },
    )
    if existing_period_id is None:
        await session.execute(
            text(
                """
                INSERT INTO fiscal_periods (
                    id, name, start_date, end_date, status, fiscal_year_id,
                    organization_id, created_at, updated_at
                ) VALUES (
                    :id, 'November-2026', '2026-11-01', '2026-11-30',
                    'OPEN', :fiscal_year_id, :organization_id, NOW(), NOW()
                )
                """
            ),
            {
                "id": fiscal_period_id,
                "fiscal_year_id": fiscal_year_id,
                "organization_id": context["organization_id"],
            },
        )
    await session.execute(
        text(
            """
            INSERT INTO accounts (
                id, organization_id, code, name, is_active,
                account_type, level, path, created_at, updated_at
            ) VALUES (
                :id, :organization_id, :code, 'Receipt counterpart account',
                TRUE, 'LIABILITY', 1, '/RECEIPT/', NOW(), NOW()
            )
            """
        ),
        {
            "id": counterpart_account_id,
            "organization_id": context["organization_id"],
            "code": f"R{hashlib.sha256(suffix.encode('utf-8')).hexdigest()[:12].upper()}",
        },
    )

    entry = await JournalEntryService(session).create(
        context["organization_id"],
        context["actor_id"],
        JournalEntryCreate(
            fiscal_period_id=fiscal_period_id,
            entry_date=date(2026, 11, 28),
            reference=f"RCPT-{suffix[:12].upper()}",
            description=f"Bank receipt posting {suffix}",
            idempotency_key=f"journal-link-{suffix}",
            lines=[
                JournalEntryLineCreate(
                    account_id=bank_ledger_account_id,
                    debit=amount,
                    credit=Decimal("0.00"),
                ),
                JournalEntryLineCreate(
                    account_id=counterpart_account_id,
                    debit=Decimal("0.00"),
                    credit=amount,
                ),
            ],
        ),
    )
    if not post:
        return entry.id, None

    poster_id = await add_matching_actor(
        session,
        context["organization_id"],
        f"{suffix}-poster",
        role="ACCOUNTANT",
    )
    await JournalEntryService(session).post(
        context["organization_id"],
        entry.id,
        poster_id,
    )
    return entry.id, poster_id


async def create_confirmed_receipt_match(
    session: AsyncSession,
    context: dict[str, str],
    suffix: str,
) -> tuple[str, dict, str]:
    receipt_id = await add_receipt(
        session,
        context,
        suffix=f"{suffix}-receipt",
        receipt_number=f"RCPT-LINK-{suffix[:10].upper()}",
    )
    confirmer_id = await add_matching_actor(
        session,
        context["organization_id"],
        f"{suffix}-confirmer",
        role="MANAGER",
    )
    transaction_id = f"match-transaction-{context['organization_id'].removeprefix('match-org-')}-initial"
    reconciliation = CustomerReceiptReconciliationService(session)
    proposal = await reconciliation.propose(
        context["organization_id"],
        context["actor_id"],
        context["bank_account_id"],
        transaction_id,
        receipt_id,
        f"proposal-ledger-link-{suffix}",
    )
    confirmation = await reconciliation.confirm(
        context["organization_id"],
        confirmer_id,
        context["bank_account_id"],
        transaction_id,
        proposal["id"],
        f"confirm-ledger-link-{suffix}",
    )
    return receipt_id, confirmation, confirmer_id


async def approve_journal_reversal(
    session: AsyncSession,
    organization_id: str,
    journal_entry_id: str,
    requester_id: str,
    approver_id: str,
    idempotency_key: str,
):
    service = JournalEntryService(session)
    request = await service.request_reversal(
        organization_id,
        journal_entry_id,
        requester_id,
        "Integration-only request to correct the linked posted journal",
    )
    decision = await service.decide_reversal(
        organization_id,
        journal_entry_id,
        request.request_id,
        approver_id,
        JournalEntryReversalDecision(
            approve=True,
            reason="Integration-only independent approval of the linked journal correction",
            reversal=JournalEntryReverse(
                idempotency_key=idempotency_key,
                description="Integration-only approved journal reversal",
            ),
        ),
    )
    return decision["reversal"]


@pytest.mark.asyncio
async def test_postgres_ledger_link_is_idempotent_append_only_and_replaceable_after_journal_reversal():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        _, confirmation, confirmer_id = await create_confirmed_receipt_match(
            session, context, suffix
        )
        transaction_id = f"match-transaction-{suffix}-initial"
        linker_id = await add_matching_actor(
            session,
            context["organization_id"],
            f"{suffix}-linker",
            role="ACCOUNTANT",
        )
        journal_entry_id, poster_id = await create_journal_entry_for_bank_receipt(
            session, context, f"{suffix}-first"
        )
        assert poster_id is not None

        service = CustomerReceiptLedgerLinkService(session)
        link = await service.link_posted_entry(
            context["organization_id"],
            linker_id,
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
            journal_entry_id,
            f"ledger-link-{suffix}-1",
        )
        repeated = await service.link_posted_entry(
            context["organization_id"],
            linker_id,
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
            journal_entry_id,
            f"ledger-link-{suffix}-1",
        )
        assert link["journal_entry_status"] == "POSTED"
        assert link["link_sequence"] == 1
        assert repeated["id"] == link["id"]
        assert link["evidence"]["verification"]["source_sha256_verified"] is True
        assert link["evidence"]["verification"]["journal_lines_match_ledger_postings"] is True

        with pytest.raises(HTTPException) as same_confirmer_error:
            await service.link_posted_entry(
                context["organization_id"],
                confirmer_id,
                context["bank_account_id"],
                transaction_id,
                confirmation["id"],
                journal_entry_id,
                f"ledger-link-{suffix}-same-confirmer",
            )
        assert same_confirmer_error.value.status_code == 403

        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "UPDATE bank_reconciliation_ledger_links "
                        "SET idempotency_key = 'tampered' WHERE id = :link_id"
                    ),
                    {"link_id": link["id"]},
                )
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        "DELETE FROM bank_reconciliation_ledger_links WHERE id = :link_id"
                    ),
                    {"link_id": link["id"]},
                )
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(text("TRUNCATE bank_reconciliation_ledger_links"))

        await approve_journal_reversal(
            session,
            context["organization_id"],
            journal_entry_id,
            poster_id,
            confirmer_id,
            f"reverse-ledger-link-{suffix}",
        )
        replacement_entry_id, replacement_poster_id = await create_journal_entry_for_bank_receipt(
            session, context, f"{suffix}-replacement"
        )
        assert replacement_poster_id is not None
        replacement = await service.link_posted_entry(
            context["organization_id"],
            linker_id,
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
            replacement_entry_id,
            f"ledger-link-{suffix}-2",
        )
        assert replacement["link_sequence"] == 2
        assert replacement["previous_link_id"] == link["id"]

        history = await service.list_links(
            context["organization_id"],
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
        )
        assert [item["journal_entry_status"] for item in history] == [
            "REVERSED",
            "POSTED",
        ]
        assert [item["link_sequence"] for item in history] == [1, 2]

        audit_valid, audit_count = await AuditLogRepository(session).inspect_organization_chain(
            context["organization_id"]
        )
        assert audit_valid is True
        assert audit_count == 11


@pytest.mark.asyncio
async def test_postgres_ledger_link_rejects_unposted_and_mismatched_journal_entries_at_service_and_database():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        _, confirmation, _ = await create_confirmed_receipt_match(
            session, context, suffix
        )
        transaction_id = f"match-transaction-{suffix}-initial"
        linker_id = await add_matching_actor(
            session,
            context["organization_id"],
            f"{suffix}-linker",
            role="ACCOUNTANT",
        )
        service = CustomerReceiptLedgerLinkService(session)

        draft_entry_id, _ = await create_journal_entry_for_bank_receipt(
            session,
            context,
            f"{suffix}-draft",
            post=False,
        )
        with pytest.raises(HTTPException) as draft_error:
            await service.link_posted_entry(
                context["organization_id"],
                linker_id,
                context["bank_account_id"],
                transaction_id,
                confirmation["id"],
                draft_entry_id,
                f"ledger-link-{suffix}-draft",
            )
        assert draft_error.value.status_code == 409

        wrong_entry_id, _ = await create_journal_entry_for_bank_receipt(
            session,
            context,
            f"{suffix}-wrong-amount",
            amount=Decimal("124.00"),
            post=True,
        )
        with pytest.raises(HTTPException) as amount_error:
            await service.link_posted_entry(
                context["organization_id"],
                linker_id,
                context["bank_account_id"],
                transaction_id,
                confirmation["id"],
                wrong_entry_id,
                f"ledger-link-{suffix}-wrong-amount",
            )
        assert amount_error.value.status_code == 409

        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        """
                        INSERT INTO bank_reconciliation_ledger_links (
                            id, created_at, updated_at, organization_id,
                            reconciliation_event_id, journal_entry_id,
                            link_sequence, previous_link_id, actor_id,
                            idempotency_key, request_hash, linked_at, evidence_json
                        ) VALUES (
                            :id, NOW(), NOW(), :organization_id,
                            :event_id, :journal_entry_id, 1, NULL, :actor_id,
                            :idempotency_key, :request_hash, :linked_at, '{}'
                        )
                        """
                    ),
                    {
                        "id": f"direct-invalid-link-{suffix}",
                        "organization_id": context["organization_id"],
                        "event_id": confirmation["id"],
                        "journal_entry_id": wrong_entry_id,
                        "actor_id": linker_id,
                        "idempotency_key": f"direct-invalid-{suffix}",
                        "request_hash": hashlib.sha256(
                            f"direct-invalid-{suffix}".encode("utf-8")
                        ).hexdigest(),
                        "linked_at": datetime.now(timezone.utc),
                    },
                )

        link_count = await session.scalar(
            text(
                "SELECT COUNT(*) FROM bank_reconciliation_ledger_links "
                "WHERE organization_id = :organization_id"
            ),
            {"organization_id": context["organization_id"]},
        )
        assert link_count == 0


# Exercise the real FastAPI router and JWT/tenant dependencies against PostgreSQL.
from httpx import ASGITransport, AsyncClient

from app.core.security import create_access_token
from app.db.session import get_db
from app.main import app


@asynccontextmanager
async def authenticated_api_client(session: AsyncSession):
    previous_overrides = app.dependency_overrides.copy()

    async def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://fip.test",
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


def ledger_link_api_path(
    bank_account_id: str,
    transaction_id: str,
    confirmation_event_id: str,
) -> str:
    return (
        "/api/v1/treasury/bank-statements/accounts/"
        f"{bank_account_id}/transactions/{transaction_id}/customer-reconciliation/"
        f"confirmations/{confirmation_event_id}/ledger-links"
    )


@pytest.mark.asyncio
async def test_postgres_ledger_link_api_creates_idempotently_and_reads_history():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        _, confirmation, _ = await create_confirmed_receipt_match(
            session, context, suffix
        )
        linker_id = await add_matching_actor(
            session,
            context["organization_id"],
            f"{suffix}-api-linker",
            role="ACCOUNTANT",
        )
        journal_entry_id, _ = await create_journal_entry_for_bank_receipt(
            session, context, f"{suffix}-api-first"
        )
        conflicting_entry_id, _ = await create_journal_entry_for_bank_receipt(
            session, context, f"{suffix}-api-conflict"
        )
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

        token = create_access_token(linker_id, context["organization_id"])
        headers = {"Authorization": f"Bearer {token}"}
        path = ledger_link_api_path(
            context["bank_account_id"],
            f"match-transaction-{suffix}-initial",
            confirmation["id"],
        )
        payload = {
            "journal_entry_id": journal_entry_id,
            "idempotency_key": f"api-ledger-link-{suffix}",
        }

        async with authenticated_api_client(session) as client:
            created = await client.post(path, json=payload, headers=headers)
            assert created.status_code == 201, created.text
            created_body = created.json()
            assert created_body["journal_entry_id"] == journal_entry_id
            assert created_body["journal_entry_status"] == "POSTED"
            assert created_body["link_sequence"] == 1
            assert created_body["evidence"]["verification"]["source_sha256_verified"] is True

            repeated = await client.post(path, json=payload, headers=headers)
            assert repeated.status_code == 201, repeated.text
            assert repeated.json()["id"] == created_body["id"]

            conflicting_retry = await client.post(
                path,
                json={
                    "journal_entry_id": conflicting_entry_id,
                    "idempotency_key": payload["idempotency_key"],
                },
                headers=headers,
            )
            assert conflicting_retry.status_code == 409, conflicting_retry.text

            history = await client.get(path, headers=headers)
            assert history.status_code == 200, history.text
            history_body = history.json()
            assert len(history_body) == 1
            assert history_body[0]["id"] == created_body["id"]


@pytest.mark.asyncio
async def test_postgres_ledger_link_api_enforces_authentication_permissions_and_tenant_scope():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix_a = uuid4().hex
        suffix_b = uuid4().hex
        tenant_a = await create_bank_context(session, suffix_a)
        tenant_b = await create_bank_context(session, suffix_b)
        _, confirmation, manager_id = await create_confirmed_receipt_match(
            session, tenant_a, suffix_a
        )
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

        manager_token = create_access_token(manager_id, tenant_a["organization_id"])
        manager_headers = {"Authorization": f"Bearer {manager_token}"}
        own_path = ledger_link_api_path(
            tenant_a["bank_account_id"],
            f"match-transaction-{suffix_a}-initial",
            confirmation["id"],
        )
        foreign_path = ledger_link_api_path(
            tenant_b["bank_account_id"],
            f"match-transaction-{suffix_b}-initial",
            "foreign-confirmation-id",
        )

        async with authenticated_api_client(session) as client:
            unauthenticated = await client.get(own_path)
            assert unauthenticated.status_code == 401

            manager_write = await client.post(
                own_path,
                json={
                    "journal_entry_id": "not-reached-because-of-rbac",
                    "idempotency_key": f"manager-must-not-link-{suffix_a}",
                },
                headers=manager_headers,
            )
            assert manager_write.status_code == 403

            foreign_read = await client.get(foreign_path, headers=manager_headers)
            assert foreign_read.status_code == 404



def require_cleanup_identity() -> None:
    if not os.getenv("POSTGRES_CLEANUP_USER") or not os.getenv("POSTGRES_CLEANUP_PASSWORD"):
        pytest.skip(
            "Committed multi-connection fixtures require a separate privileged cleanup identity"
        )


async def cleanup_committed_test_tenant(engine, organization_id: str) -> None:
    """Remove one committed integration tenant through a separate DBA connection.

    The runtime role is deliberately unable to disable triggers or delete
    append-only evidence. Only the CI/test cleanup identity may bypass those
    guards, and every DELETE remains scoped to the generated tenant ID.
    """
    cleanup_engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=os.environ["POSTGRES_CLEANUP_USER"],
            password=os.environ["POSTGRES_CLEANUP_PASSWORD"],
            host=os.getenv("POSTGRES_SERVER") or engine.url.host,
            port=int(os.getenv("POSTGRES_PORT", str(engine.url.port or 5432))),
            database=os.getenv("POSTGRES_DB") or engine.url.database,
        ),
        pool_pre_ping=True,
    )
    try:
        async with cleanup_engine.begin() as connection:
            await connection.execute(
                text("SET LOCAL session_replication_role = 'replica'")
            )
            user_ids = (
                await connection.execute(
                    text(
                        "SELECT user_id FROM public.organization_memberships "
                        "WHERE organization_id = :organization_id"
                    ),
                    {"organization_id": organization_id},
                )
            ).scalars().all()

            # JournalEntryLine is the only fixture child table without its own
            # organization_id column; remove it before tenant-scoped parent rows.
            await connection.execute(
                text(
                    """
                    DELETE FROM public.journal_entry_lines
                     WHERE journal_entry_id IN (
                        SELECT id FROM public.journal_entries
                         WHERE organization_id = :organization_id
                     )
                    """
                ),
                {"organization_id": organization_id},
            )

            tenant_tables = (
                await connection.execute(
                    text(
                        """
                        SELECT c.table_name
                          FROM information_schema.columns AS c
                          JOIN information_schema.tables AS t
                            ON t.table_schema = c.table_schema
                           AND t.table_name = c.table_name
                         WHERE c.table_schema = 'public'
                           AND t.table_type = 'BASE TABLE'
                           AND c.column_name = 'organization_id'
                           AND c.table_name <> 'organizations'
                         ORDER BY c.table_name
                        """
                    )
                )
            ).scalars().all()
            for table_name in tenant_tables:
                quoted_table = table_name.replace('"', '""')
                await connection.execute(
                    text(
                        f'DELETE FROM public."{quoted_table}" '
                        "WHERE organization_id = :organization_id"
                    ),
                    {"organization_id": organization_id},
                )

            for user_id in user_ids:
                await connection.execute(
                    text("DELETE FROM public.users WHERE id = :user_id"),
                    {"user_id": user_id},
                )
            await connection.execute(
                text("DELETE FROM public.organizations WHERE id = :organization_id"),
                {"organization_id": organization_id},
            )

    finally:
        await cleanup_engine.dispose()

@pytest.mark.asyncio
async def test_postgres_ledger_link_concurrent_duplicate_requests_are_idempotent_across_connections():
    require_cleanup_identity()
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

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
        pool_size=2,
        max_overflow=0,
    )
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    organization_id: str | None = None

    try:
        async with session_factory() as setup_session:
            suffix = uuid4().hex
            context = await create_bank_context(setup_session, suffix)
            _, confirmation, _ = await create_confirmed_receipt_match(
                setup_session,
                context,
                suffix,
            )
            linker_id = await add_matching_actor(
                setup_session,
                context["organization_id"],
                f"{suffix}-concurrent-linker",
                role="ACCOUNTANT",
            )
            journal_entry_id, _ = await create_journal_entry_for_bank_receipt(
                setup_session,
                context,
                f"{suffix}-concurrent",
            )
            await setup_session.commit()
            organization_id = context["organization_id"]

        transaction_id = f"match-transaction-{suffix}-initial"
        idempotency_key = f"ledger-link-concurrent-{suffix}"
        start = asyncio.Event()
        ready: asyncio.Queue[int] = asyncio.Queue()

        async def concurrent_request() -> tuple[int, dict | Exception]:
            async with session_factory() as session:
                backend_pid = int(
                    await session.scalar(text("SELECT pg_backend_pid()"))
                )
                await ready.put(backend_pid)
                await start.wait()
                try:
                    result = await CustomerReceiptLedgerLinkService(
                        session
                    ).link_posted_entry(
                        organization_id,
                        linker_id,
                        context["bank_account_id"],
                        transaction_id,
                        confirmation["id"],
                        journal_entry_id,
                        idempotency_key,
                    )
                    return backend_pid, result
                except Exception as exc:
                    return backend_pid, exc

        tasks = [
            asyncio.create_task(concurrent_request()),
            asyncio.create_task(concurrent_request()),
        ]
        backend_pids = [await ready.get(), await ready.get()]
        start.set()
        outcomes = await asyncio.gather(*tasks)

        # Both requests hold distinct physical PostgreSQL connections while
        # waiting at the barrier; this is not a same-session concurrency test.
        assert len(set(backend_pids)) == 2
        assert all(not isinstance(result, Exception) for _, result in outcomes)

        first_result = outcomes[0][1]
        second_result = outcomes[1][1]
        assert isinstance(first_result, dict)
        assert isinstance(second_result, dict)
        assert first_result["id"] == second_result["id"]
        assert first_result["link_sequence"] == 1
        assert second_result["link_sequence"] == 1

        async with session_factory() as verify_session:
            persisted_links = (
                await verify_session.execute(
                    text(
                        """
                        SELECT id
                          FROM public.bank_reconciliation_ledger_links
                         WHERE organization_id = :organization_id
                           AND reconciliation_event_id = :event_id
                        """
                    ),
                    {
                        "organization_id": organization_id,
                        "event_id": confirmation["id"],
                    },
                )
            ).scalars().all()
            audit_count = await verify_session.scalar(
                text(
                    """
                    SELECT COUNT(*)
                      FROM public.audit_logs
                     WHERE organization_id = :organization_id
                       AND action = 'BANK_RECONCILIATION_LEDGER_LINKED'
                    """
                ),
                {"organization_id": organization_id},
            )

        assert persisted_links == [first_result["id"]]
        assert audit_count == 1

        # A different idempotency key is a new command, not a replay. The
        # already-active link must prevent a second accounting association.
        async with session_factory() as conflict_session:
            with pytest.raises(HTTPException) as conflict:
                await CustomerReceiptLedgerLinkService(
                    conflict_session
                ).link_posted_entry(
                    organization_id,
                    linker_id,
                    context["bank_account_id"],
                    transaction_id,
                    confirmation["id"],
                    journal_entry_id,
                    f"{idempotency_key}-different-command",
                )
            assert conflict.value.status_code == 409
    finally:
        try:
            if organization_id is not None:
                await cleanup_committed_test_tenant(engine, organization_id)
        finally:
            await engine.dispose()

@pytest.mark.asyncio
async def test_postgres_reconciliation_ledger_link_blocks_reversal_until_journal_entry_is_reversed():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        _, confirmation, _ = await create_confirmed_receipt_match(
            session, context, suffix
        )
        transaction_id = f"match-transaction-{suffix}-initial"

        linker_id = await add_matching_actor(
            session,
            context["organization_id"],
            f"{suffix}-ledger-linker",
            role="ACCOUNTANT",
        )
        journal_entry_id, _ = await create_journal_entry_for_bank_receipt(
            session, context, f"{suffix}-linked-entry"
        )
        link_service = CustomerReceiptLedgerLinkService(session)
        link = await link_service.link_posted_entry(
            context["organization_id"],
            linker_id,
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
            journal_entry_id,
            f"ledger-link-reversal-guard-{suffix}",
        )
        assert link["journal_entry_status"] == "POSTED"

        reconciliation_service = CustomerReceiptReconciliationService(session)
        reconciliation_reverser_id = await add_matching_actor(
            session,
            context["organization_id"],
            f"{suffix}-reconciliation-reverser",
            role="MANAGER",
        )
        with pytest.raises(HTTPException) as active_link_error:
            await reconciliation_service.reverse(
                context["organization_id"],
                reconciliation_reverser_id,
                context["bank_account_id"],
                transaction_id,
                confirmation["id"],
                f"reverse-reconciliation-before-ledger-{suffix}",
                "The linked journal entry has not yet been reversed",
            )
        assert active_link_error.value.status_code == 409

        history_before = await reconciliation_service.history(
            context["organization_id"],
            context["bank_account_id"],
            transaction_id,
        )
        assert [event["event_type"] for event in history_before] == [
            "PROPOSED",
            "CONFIRMED",
        ]

        # Exercise the database guard independently of the application service.
        # Direct SQL must not bypass the requirement to reverse the linked entry.
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await session.execute(
                    text(
                        """
                        INSERT INTO bank_reconciliation_events (
                            id, organization_id, bank_transaction_id, receipt_id,
                            event_sequence, event_type, previous_event_id, actor_id,
                            idempotency_key, occurred_at, reason, matching_basis,
                            evidence_json
                        ) VALUES (
                            :id, :organization_id, :transaction_id, :receipt_id,
                            3, 'REVERSED', :previous_event_id, :actor_id,
                            :idempotency_key, :occurred_at, :reason, NULL, NULL
                        )
                        """
                    ),
                    {
                        "id": f"direct-reversal-{suffix}",
                        "organization_id": context["organization_id"],
                        "transaction_id": transaction_id,
                        "receipt_id": confirmation["receipt_id"],
                        "previous_event_id": confirmation["id"],
                        "actor_id": reconciliation_reverser_id,
                        "idempotency_key": f"direct-reversal-{suffix}",
                        "occurred_at": datetime.now(timezone.utc),
                        "reason": "Direct SQL must respect the linked journal state",
                    },
                )

        reversal_actor_id = await add_matching_actor(
            session,
            context["organization_id"],
            f"{suffix}-journal-reverser",
            role="ACCOUNTANT",
        )
        await approve_journal_reversal(
            session,
            context["organization_id"],
            journal_entry_id,
            reversal_actor_id,
            reconciliation_reverser_id,
            f"reverse-linked-journal-{suffix}",
        )

        reversed_event = await reconciliation_service.reverse(
            context["organization_id"],
            reconciliation_reverser_id,
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
            f"reverse-reconciliation-after-ledger-{suffix}",
            "The linked journal entry was reversed first",
        )
        assert reversed_event["event_type"] == "REVERSED"

        history_after = await reconciliation_service.history(
            context["organization_id"],
            context["bank_account_id"],
            transaction_id,
        )
        assert [event["event_type"] for event in history_after] == [
            "PROPOSED",
            "CONFIRMED",
            "REVERSED",
        ]

        link_history = await link_service.list_links(
            context["organization_id"],
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
        )
        assert len(link_history) == 1
        assert link_history[0]["journal_entry_status"] == "REVERSED"

        audit_valid, _ = await AuditLogRepository(session).inspect_organization_chain(
            context["organization_id"]
        )
        assert audit_valid is True

@pytest.mark.asyncio
async def test_postgres_ledger_link_and_reconciliation_reversal_serialize_across_connections():
    require_cleanup_identity()
    """A link and a reconciliation reversal must serialize on the same bank movement."""
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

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
        pool_size=2,
        max_overflow=0,
    )
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    organization_id: str | None = None

    try:
        async with session_factory() as setup_session:
            suffix = uuid4().hex
            context = await create_bank_context(setup_session, suffix)
            organization_id = context["organization_id"]
            _, confirmation, _ = await create_confirmed_receipt_match(
                setup_session,
                context,
                suffix,
            )
            linker_id = await add_matching_actor(
                setup_session,
                organization_id,
                f"{suffix}-race-linker",
                role="ACCOUNTANT",
            )
            journal_entry_id, _ = await create_journal_entry_for_bank_receipt(
                setup_session,
                context,
                f"{suffix}-race-entry",
            )
            reverser_id = await add_matching_actor(
                setup_session,
                organization_id,
                f"{suffix}-race-reverser",
                role="MANAGER",
            )
            await setup_session.commit()

        transaction_id = f"match-transaction-{suffix}-initial"
        start = asyncio.Event()
        ready: asyncio.Queue[tuple[str, int]] = asyncio.Queue()

        async def create_link() -> tuple[str, int, dict | int]:
            async with session_factory() as session:
                backend_pid = int(await session.scalar(text("SELECT pg_backend_pid()")))
                await ready.put(("link", backend_pid))
                await start.wait()
                try:
                    result = await CustomerReceiptLedgerLinkService(
                        session
                    ).link_posted_entry(
                        organization_id,
                        linker_id,
                        context["bank_account_id"],
                        transaction_id,
                        confirmation["id"],
                        journal_entry_id,
                        f"race-link-{suffix}",
                    )
                    return "link", backend_pid, result
                except HTTPException as exc:
                    return "link", backend_pid, exc.status_code

        async def reverse_reconciliation() -> tuple[str, int, dict | int]:
            async with session_factory() as session:
                backend_pid = int(await session.scalar(text("SELECT pg_backend_pid()")))
                await ready.put(("reverse", backend_pid))
                await start.wait()
                try:
                    result = await CustomerReceiptReconciliationService(
                        session
                    ).reverse(
                        organization_id,
                        reverser_id,
                        context["bank_account_id"],
                        transaction_id,
                        confirmation["id"],
                        f"race-reversal-{suffix}",
                        "Concurrent reversal integrity test",
                    )
                    return "reverse", backend_pid, result
                except HTTPException as exc:
                    return "reverse", backend_pid, exc.status_code

        tasks = [
            asyncio.create_task(create_link()),
            asyncio.create_task(reverse_reconciliation()),
        ]
        ready_items = [await ready.get(), await ready.get()]
        assert {name for name, _ in ready_items} == {"link", "reverse"}
        assert len({pid for _, pid in ready_items}) == 2

        # Both independent PostgreSQL backends are ready before either command starts.
        start.set()
        outcomes = await asyncio.wait_for(asyncio.gather(*tasks), timeout=30)

        successful = [outcome for outcome in outcomes if isinstance(outcome[2], dict)]
        conflicted = [outcome for outcome in outcomes if outcome[2] == 409]
        assert len(successful) == 1, outcomes
        assert len(conflicted) == 1, outcomes

        async with session_factory() as verify_session:
            latest_event = await verify_session.scalar(
                text(
                    """
                    SELECT event_type
                      FROM public.bank_reconciliation_events
                     WHERE organization_id = :organization_id
                       AND bank_transaction_id = :transaction_id
                     ORDER BY event_sequence DESC
                     LIMIT 1
                    """
                ),
                {
                    "organization_id": organization_id,
                    "transaction_id": transaction_id,
                },
            )
            link_count = await verify_session.scalar(
                text(
                    """
                    SELECT COUNT(*)
                      FROM public.bank_reconciliation_ledger_links
                     WHERE organization_id = :organization_id
                       AND reconciliation_event_id = :confirmation_id
                    """
                ),
                {
                    "organization_id": organization_id,
                    "confirmation_id": confirmation["id"],
                },
            )
            link_audit_count = await verify_session.scalar(
                text(
                    """
                    SELECT COUNT(*)
                      FROM public.audit_logs
                     WHERE organization_id = :organization_id
                       AND action = 'BANK_RECONCILIATION_LEDGER_LINKED'
                    """
                ),
                {"organization_id": organization_id},
            )
            reversal_audit_count = await verify_session.scalar(
                text(
                    """
                    SELECT COUNT(*)
                      FROM public.audit_logs
                     WHERE organization_id = :organization_id
                       AND action = 'BANK_RECEIPT_MATCH_REVERSED'
                    """
                ),
                {"organization_id": organization_id},
            )
            journal_status = await verify_session.scalar(
                text(
                    """
                    SELECT status::text
                      FROM public.journal_entries
                     WHERE organization_id = :organization_id
                       AND id = :journal_entry_id
                    """
                ),
                {
                    "organization_id": organization_id,
                    "journal_entry_id": journal_entry_id,
                },
            )
            audit_valid, _ = await AuditLogRepository(
                verify_session
            ).inspect_organization_chain(organization_id)

        assert audit_valid is True
        winner = successful[0][0]
        if winner == "link":
            assert latest_event == "CONFIRMED"
            assert link_count == 1
            assert link_audit_count == 1
            assert reversal_audit_count == 0
            assert journal_status == "POSTED"
        else:
            assert winner == "reverse"
            assert latest_event == "REVERSED"
            assert link_count == 0
            assert link_audit_count == 0
            assert reversal_audit_count == 1
            assert journal_status == "POSTED"
    finally:
        try:
            if organization_id is not None:
                await cleanup_committed_test_tenant(engine, organization_id)
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_ledger_link_status_api_tracks_reconciliation_lifecycle():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        transaction_id = f"match-transaction-{suffix}-initial"
        linker_id = await add_matching_actor(
            session,
            context["organization_id"],
            f"{suffix}-status-linker",
            role="ACCOUNTANT",
        )
        token = create_access_token(linker_id, context["organization_id"])
        headers = {"Authorization": f"Bearer {token}"}
        status_path = (
            "/api/v1/treasury/bank-statements/accounts/"
            f"{context['bank_account_id']}/transactions/{transaction_id}/"
            "customer-reconciliation/status"
        )

        async with authenticated_api_client(session) as client:
            unmatched = await client.get(status_path, headers=headers)
            assert unmatched.status_code == 200, unmatched.text
            assert unmatched.json()["status"] == "UNMATCHED"
            assert unmatched.json()["latest_event"] is None
            assert unmatched.json()["latest_ledger_link"] is None

            _, confirmation, confirmer_id = await create_confirmed_receipt_match(
                session, context, suffix
            )
            journal_entry_id, _ = await create_journal_entry_for_bank_receipt(
                session, context, f"{suffix}-status-entry"
            )
            await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

            confirmed = await client.get(status_path, headers=headers)
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json()["status"] == "CONFIRMED_NOT_LINKED"
            assert confirmed.json()["latest_event"]["id"] == confirmation["id"]
            assert confirmed.json()["latest_event"]["event_type"] == "CONFIRMED"

            link_path = ledger_link_api_path(
                context["bank_account_id"],
                transaction_id,
                confirmation["id"],
            )
            linked = await client.post(
                link_path,
                json={
                    "journal_entry_id": journal_entry_id,
                    "idempotency_key": f"status-ledger-link-{suffix}",
                },
                headers=headers,
            )
            assert linked.status_code == 201, linked.text
            link_id = linked.json()["id"]

            linked_status = await client.get(status_path, headers=headers)
            assert linked_status.status_code == 200, linked_status.text
            assert linked_status.json()["status"] == "LINKED_TO_POSTED_ENTRY"
            assert linked_status.json()["latest_ledger_link"]["id"] == link_id
            assert (
                linked_status.json()["latest_ledger_link"]["journal_entry_status"]
                == "POSTED"
            )

            reversal_actor_id = await add_matching_actor(
                session,
                context["organization_id"],
                f"{suffix}-status-journal-reverser",
                role="ACCOUNTANT",
            )
            await approve_journal_reversal(
                session,
                context["organization_id"],
                journal_entry_id,
                reversal_actor_id,
                confirmer_id,
                f"status-reverse-journal-{suffix}",
            )

            reversed_journal_status = await client.get(
                status_path,
                headers=headers,
            )
            assert reversed_journal_status.status_code == 200, reversed_journal_status.text
            assert (
                reversed_journal_status.json()["status"]
                == "LINKED_ENTRY_REVERSED"
            )
            assert (
                reversed_journal_status.json()["latest_ledger_link"][
                    "journal_entry_status"
                ]
                == "REVERSED"
            )

            reconciliation_reverser_id = await add_matching_actor(
                session,
                context["organization_id"],
                f"{suffix}-status-reconciliation-reverser",
                role="MANAGER",
            )
            manager_token = create_access_token(
                reconciliation_reverser_id,
                context["organization_id"],
            )
            reversal = await client.post(
                "/api/v1/treasury/bank-statements/accounts/"
                f"{context['bank_account_id']}/transactions/{transaction_id}/"
                f"customer-reconciliation/confirmations/{confirmation['id']}/reversal",
                json={
                    "idempotency_key": f"status-reverse-reconciliation-{suffix}",
                    "reason": "Journal entry reversed before reconciliation",
                },
                headers={"Authorization": f"Bearer {manager_token}"},
            )
            assert reversal.status_code == 200, reversal.text
            assert reversal.json()["event_type"] == "REVERSED"

            final_status = await client.get(status_path, headers=headers)
            assert final_status.status_code == 200, final_status.text
            assert final_status.json()["status"] == "REVERSED"
            assert final_status.json()["latest_event"]["event_type"] == "REVERSED"
            assert final_status.json()["latest_ledger_link"]["id"] == link_id
            assert (
                final_status.json()["latest_ledger_link"]["journal_entry_status"]
                == "REVERSED"
            )

        audit_valid, _ = await AuditLogRepository(session).inspect_organization_chain(
            context["organization_id"]
        )
        assert audit_valid is True



@pytest.mark.asyncio
async def test_postgres_customer_reconciliation_worklist_api_is_tenant_scoped_and_keyset_paginated():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        foreign_context = await create_bank_context(session, f"{suffix}-foreign")
        older_transaction_id = await add_bank_movement(
            session,
            context,
            suffix=f"{suffix}-older",
            reference=None,
            amount=Decimal("75.00"),
            transaction_date=date(2026, 11, 27),
        )
        oldest_transaction_id = await add_bank_movement(
            session,
            context,
            suffix=f"{suffix}-oldest",
            reference=None,
            amount=Decimal("50.00"),
            transaction_date=date(2026, 11, 26),
        )
        outflow_transaction_id = await add_bank_movement(
            session,
            context,
            suffix=f"{suffix}-outflow",
            reference=None,
            amount=Decimal("-25.00"),
            transaction_date=date(2026, 11, 25),
        )
        receipt_id = await add_receipt(
            session,
            context,
            suffix=f"{suffix}-worklist",
            receipt_number=f"RCPT-WORKLIST-{suffix[:8].upper()}",
        )
        transaction_id = f"match-transaction-{suffix}-initial"
        proposal = await CustomerReceiptReconciliationService(session).propose(
            context["organization_id"],
            context["actor_id"],
            context["bank_account_id"],
            transaction_id,
            receipt_id,
            f"worklist-proposal-{suffix}",
        )
        assert proposal["event_type"] == "PROPOSED"
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

        audit_count_before = await session.scalar(
            text(
                "SELECT COUNT(*) FROM audit_logs WHERE organization_id = :organization_id"
            ),
            {"organization_id": context["organization_id"]},
        )
        token = create_access_token(
            context["actor_id"],
            context["organization_id"],
        )
        headers = {"Authorization": f"Bearer {token}"}
        path = (
            "/api/v1/treasury/bank-statements/accounts/"
            f"{context['bank_account_id']}/customer-reconciliation/worklist"
        )

        async with authenticated_api_client(session) as client:
            first_page = await client.get(path, params={"limit": 2}, headers=headers)
            assert first_page.status_code == 200, first_page.text
            first_body = first_page.json()
            assert first_body["item_count"] == 2
            assert [
                item["bank_transaction_id"] for item in first_body["items"]
            ] == [transaction_id, older_transaction_id]
            assert first_body["items"][0]["status"] == "PROPOSAL_PENDING"
            assert first_body["items"][0]["latest_event_id"] == proposal["id"]
            assert first_body["items"][1]["status"] == "UNMATCHED"
            assert first_body["next_cursor"]

            second_page = await client.get(
                path,
                params={"limit": 2, "cursor": first_body["next_cursor"]},
                headers=headers,
            )
            assert second_page.status_code == 200, second_page.text
            second_body = second_page.json()
            assert [
                item["bank_transaction_id"] for item in second_body["items"]
            ] == [oldest_transaction_id, outflow_transaction_id]
            assert second_body["items"][0]["status"] == "UNMATCHED"
            assert second_body["items"][1]["status"] == "NOT_APPLICABLE"
            assert second_body["next_cursor"] is None

            not_applicable_only = await client.get(
                path,
                params={"status": "NOT_APPLICABLE"},
                headers=headers,
            )
            assert not_applicable_only.status_code == 200, not_applicable_only.text
            assert [
                item["bank_transaction_id"]
                for item in not_applicable_only.json()["items"]
            ] == [outflow_transaction_id]

            pending_only = await client.get(
                path,
                params={"status": "PROPOSAL_PENDING"},
                headers=headers,
            )
            assert pending_only.status_code == 200, pending_only.text
            assert [
                item["bank_transaction_id"]
                for item in pending_only.json()["items"]
            ] == [transaction_id]

            date_window = await client.get(
                path,
                params={
                    "start_date": "2026-11-27",
                    "end_date": "2026-11-28",
                },
                headers=headers,
            )
            assert date_window.status_code == 200, date_window.text
            assert [
                item["bank_transaction_id"]
                for item in date_window.json()["items"]
            ] == [transaction_id, older_transaction_id]

            invalid_cursor = await client.get(
                path,
                params={"cursor": "not-a-valid-cursor"},
                headers=headers,
            )
            assert invalid_cursor.status_code == 422

            incompatible_cursor = await client.get(
                path,
                params={
                    "status": "PROPOSAL_PENDING",
                    "cursor": first_body["next_cursor"],
                },
                headers=headers,
            )
            assert incompatible_cursor.status_code == 422

            invalid_status = await client.get(
                path,
                params={"status": "UNKNOWN"},
                headers=headers,
            )
            assert invalid_status.status_code == 422

            unauthenticated = await client.get(path)
            assert unauthenticated.status_code == 401

            foreign_account_path = (
                "/api/v1/treasury/bank-statements/accounts/"
                f"{foreign_context['bank_account_id']}/customer-reconciliation/worklist"
            )
            foreign_account = await client.get(
                foreign_account_path,
                headers=headers,
            )
            assert foreign_account.status_code == 404

            summary_path = (
                "/api/v1/treasury/bank-statements/accounts/"
                f"{context['bank_account_id']}/customer-reconciliation/summary"
            )
            summary_response = await client.get(summary_path, headers=headers)
            assert summary_response.status_code == 200, summary_response.text
            summary = summary_response.json()
            assert summary["currency_code"] == "XAF"
            assert summary["transaction_count"] == 4
            assert summary["inflow_count"] == 3
            assert summary["outflow_count"] == 1
            assert Decimal(summary["inflow_amount"]) == Decimal("250.00")
            assert Decimal(summary["outflow_amount"]) == Decimal("25.00")
            assert Decimal(summary["net_movement"]) == Decimal("225.00")
            assert Decimal(summary["net_movement"]) == (
                Decimal(summary["inflow_amount"])
                - Decimal(summary["outflow_amount"])
            )
            status_totals = {
                item["status"]: item for item in summary["status_totals"]
            }
            assert sum(
                item["transaction_count"] for item in status_totals.values()
            ) == summary["transaction_count"]
            assert status_totals["PROPOSAL_PENDING"]["transaction_count"] == 1
            assert Decimal(
                status_totals["PROPOSAL_PENDING"]["signed_amount"]
            ) == Decimal("125.00")
            assert status_totals["UNMATCHED"]["transaction_count"] == 2
            assert Decimal(status_totals["UNMATCHED"]["signed_amount"]) == Decimal(
                "125.00"
            )
            assert status_totals["NOT_APPLICABLE"]["transaction_count"] == 1
            assert Decimal(
                status_totals["NOT_APPLICABLE"]["signed_amount"]
            ) == Decimal("-25.00")

            filtered_summary_response = await client.get(
                summary_path,
                params={"start_date": "2026-11-27", "end_date": "2026-11-28"},
                headers=headers,
            )
            assert filtered_summary_response.status_code == 200
            filtered_summary = filtered_summary_response.json()
            assert filtered_summary["transaction_count"] == 2
            assert filtered_summary["inflow_count"] == 2
            assert filtered_summary["outflow_count"] == 0
            assert Decimal(filtered_summary["inflow_amount"]) == Decimal("200.00")
            assert Decimal(filtered_summary["outflow_amount"]) == Decimal("0.00")
            assert Decimal(filtered_summary["net_movement"]) == Decimal("200.00")

            empty_summary_response = await client.get(
                summary_path,
                params={"start_date": "2026-11-29"},
                headers=headers,
            )
            assert empty_summary_response.status_code == 200
            empty_summary = empty_summary_response.json()
            assert empty_summary["transaction_count"] == 0
            assert empty_summary["inflow_count"] == 0
            assert empty_summary["outflow_count"] == 0
            assert Decimal(empty_summary["inflow_amount"]) == Decimal("0.00")
            assert Decimal(empty_summary["outflow_amount"]) == Decimal("0.00")
            assert Decimal(empty_summary["net_movement"]) == Decimal("0.00")
            assert all(
                item["transaction_count"] == 0
                and Decimal(item["signed_amount"]) == Decimal("0.00")
                for item in empty_summary["status_totals"]
            )

            invalid_summary_range = await client.get(
                summary_path,
                params={"start_date": "2026-11-29", "end_date": "2026-11-28"},
                headers=headers,
            )
            assert invalid_summary_range.status_code == 422

            unauthenticated_summary = await client.get(summary_path)
            assert unauthenticated_summary.status_code == 401

            foreign_summary_path = (
                "/api/v1/treasury/bank-statements/accounts/"
                f"{foreign_context['bank_account_id']}/customer-reconciliation/summary"
            )
            foreign_summary = await client.get(
                foreign_summary_path,
                headers=headers,
            )
            assert foreign_summary.status_code == 404

        audit_count_after = await session.scalar(
            text(
                "SELECT COUNT(*) FROM audit_logs WHERE organization_id = :organization_id"
            ),
            {"organization_id": context["organization_id"]},
        )
        assert audit_count_after == audit_count_before


@pytest.mark.asyncio
async def test_postgres_customer_reconciliation_portfolio_summary_keeps_accounts_and_currencies_separate():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        foreign_context = await create_bank_context(session, f"{suffix}-foreign")

        portfolio_accounts = [
            {
                "ledger_id": f"portfolio-eur-ledger-{suffix}",
                "ledger_code": f"E{suffix[:10].upper()}",
                "bank_id": f"portfolio-eur-bank-{suffix}",
                "bank_name": "Portfolio EUR bank",
                "account_name": "EUR operating",
                "currency_code": "EUR",
                "is_active": True,
            },
            {
                "ledger_id": f"portfolio-usd-ledger-{suffix}",
                "ledger_code": f"U{suffix[:10].upper()}",
                "bank_id": f"portfolio-usd-bank-{suffix}",
                "bank_name": "Portfolio USD bank",
                "account_name": "USD reserve",
                "currency_code": "USD",
                "is_active": False,
            },
        ]
        for account in portfolio_accounts:
            await session.execute(
                text(
                    """
                    INSERT INTO accounts (
                        id, organization_id, code, name, is_active,
                        account_type, level, path
                    ) VALUES (
                        :id, :organization_id, :code, :name,
                        TRUE, 'ASSET', 1, '/BANK/'
                    )
                    """
                ),
                {
                    "id": account["ledger_id"],
                    "organization_id": context["organization_id"],
                    "code": account["ledger_code"],
                    "name": f"{account['currency_code']} bank ledger",
                },
            )
            await session.execute(
                text(
                    """
                    INSERT INTO treasury_bank_accounts (
                        id, organization_id, ledger_account_id, bank_name,
                        account_name, currency_code, is_active, created_by
                    ) VALUES (
                        :id, :organization_id, :ledger_account_id, :bank_name,
                        :account_name, :currency_code, :is_active, :actor_id
                    )
                    """
                ),
                {
                    "id": account["bank_id"],
                    "organization_id": context["organization_id"],
                    "ledger_account_id": account["ledger_id"],
                    "bank_name": account["bank_name"],
                    "account_name": account["account_name"],
                    "currency_code": account["currency_code"],
                    "is_active": account["is_active"],
                    "actor_id": context["actor_id"],
                },
            )

        eur_context = {
            **context,
            "bank_account_id": portfolio_accounts[0]["bank_id"],
        }
        await add_bank_movement(
            session,
            eur_context,
            suffix=f"{suffix}-eur-outflow",
            reference=None,
            amount=Decimal("-30.00"),
            transaction_date=date(2026, 11, 28),
        )
        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))

        audit_count_before = await session.scalar(
            text(
                "SELECT COUNT(*) FROM audit_logs WHERE organization_id = :organization_id"
            ),
            {"organization_id": context["organization_id"]},
        )
        token = create_access_token(
            context["actor_id"],
            context["organization_id"],
        )
        headers = {"Authorization": f"Bearer {token}"}
        path = (
            "/api/v1/treasury/bank-statements/"
            "customer-reconciliation/portfolio-summary"
        )

        async with authenticated_api_client(session) as client:
            response = await client.get(path, headers=headers)
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["organization_id"] == context["organization_id"]
            assert body["account_count"] == 3
            assert body["start_date"] is None
            assert body["end_date"] is None

            by_account = {
                item["treasury_bank_account_id"]: item for item in body["accounts"]
            }
            assert set(by_account) == {
                context["bank_account_id"],
                portfolio_accounts[0]["bank_id"],
                portfolio_accounts[1]["bank_id"],
            }
            assert foreign_context["bank_account_id"] not in by_account

            xaf = by_account[context["bank_account_id"]]
            assert xaf["currency_code"] == "XAF"
            assert xaf["transaction_count"] == 1
            assert xaf["inflow_count"] == 1
            assert xaf["outflow_count"] == 0
            assert Decimal(xaf["inflow_amount"]) == Decimal("125.00")
            assert Decimal(xaf["outflow_amount"]) == Decimal("0.00")
            assert Decimal(xaf["net_movement"]) == Decimal("125.00")
            assert Decimal(xaf["net_movement"]) == (
                Decimal(xaf["inflow_amount"]) - Decimal(xaf["outflow_amount"])
            )

            eur = by_account[portfolio_accounts[0]["bank_id"]]
            assert eur["currency_code"] == "EUR"
            assert eur["transaction_count"] == 1
            assert eur["inflow_count"] == 0
            assert eur["outflow_count"] == 1
            assert Decimal(eur["inflow_amount"]) == Decimal("0.00")
            assert Decimal(eur["outflow_amount"]) == Decimal("30.00")
            assert Decimal(eur["net_movement"]) == Decimal("-30.00")
            eur_statuses = {item["status"]: item for item in eur["status_totals"]}
            assert eur_statuses["NOT_APPLICABLE"]["transaction_count"] == 1
            assert Decimal(eur_statuses["NOT_APPLICABLE"]["signed_amount"]) == Decimal(
                "-30.00"
            )

            usd = by_account[portfolio_accounts[1]["bank_id"]]
            assert usd["currency_code"] == "USD"
            assert usd["is_active"] is False
            assert usd["transaction_count"] == 0
            assert usd["inflow_count"] == 0
            assert usd["outflow_count"] == 0
            assert Decimal(usd["inflow_amount"]) == Decimal("0.00")
            assert Decimal(usd["outflow_amount"]) == Decimal("0.00")
            assert Decimal(usd["net_movement"]) == Decimal("0.00")
            assert all(
                item["transaction_count"] == 0
                and Decimal(item["signed_amount"]) == Decimal("0.00")
                for item in usd["status_totals"]
            )

            filtered = await client.get(
                path,
                params={"start_date": "2026-11-28", "end_date": "2026-11-28"},
                headers=headers,
            )
            assert filtered.status_code == 200, filtered.text
            filtered_accounts = {
                item["treasury_bank_account_id"]: item
                for item in filtered.json()["accounts"]
            }
            assert filtered_accounts[context["bank_account_id"]]["transaction_count"] == 1
            assert filtered_accounts[portfolio_accounts[0]["bank_id"]]["transaction_count"] == 1
            assert filtered_accounts[portfolio_accounts[1]["bank_id"]]["transaction_count"] == 0

            invalid_range = await client.get(
                path,
                params={"start_date": "2026-11-29", "end_date": "2026-11-28"},
                headers=headers,
            )
            assert invalid_range.status_code == 422
            unauthenticated = await client.get(path)
            assert unauthenticated.status_code == 401

        audit_count_after = await session.scalar(
            text(
                "SELECT COUNT(*) FROM audit_logs WHERE organization_id = :organization_id"
            ),
            {"organization_id": context["organization_id"]},
        )
        assert audit_count_after == audit_count_before


@pytest.mark.asyncio
async def test_postgres_cross_domain_ledger_link_claims_serialize_on_shared_journal_entry():
    require_cleanup_identity()
    """A posted journal entry can be claimed by AR or AP, never by both concurrently."""
    from app.services.supplier_payment_ledger_link_service import SupplierPaymentLedgerLinkService
    from app.services.supplier_payment_reconciliation_service import SupplierPaymentReconciliationService

    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    suffix = uuid4().hex
    bank_date = date(2026, 11, 20)
    amount = Decimal("100.00")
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
        pool_size=4,
        max_overflow=0,
    )
    session_factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    organization_id: str | None = None
    lock_session: AsyncSession | None = None
    lock_released = False
    tasks: list[asyncio.Task] = []

    try:
        async with session_factory() as setup_session:
            receipt_reference = f"AR-CROSS-DOMAIN-{suffix[:12].upper()}"
            context = await create_bank_context(
                setup_session,
                suffix,
                reference=receipt_reference,
                amount=amount,
                transaction_date=bank_date,
            )
            organization_id = context["organization_id"]
            ar_bank_ledger_account_id = await setup_session.scalar(
                text(
                    "SELECT ledger_account_id FROM treasury_bank_accounts "
                    "WHERE organization_id = :organization_id AND id = :bank_account_id"
                ),
                {"organization_id": organization_id, "bank_account_id": context["bank_account_id"]},
            )
            assert ar_bank_ledger_account_id is not None
            receipt_id = await add_receipt(
                setup_session,
                context,
                suffix=f"{suffix}-cross-domain",
                receipt_number=receipt_reference,
                amount=amount,
                receipt_date=bank_date,
                currency_code="XAF",
            )
            confirmer_id = await add_matching_actor(
                setup_session,
                organization_id,
                f"{suffix}-cross-domain-confirmer",
                role="MANAGER",
            )
            ar_transaction_id = f"match-transaction-{suffix}-initial"
            ar_reconciliation = CustomerReceiptReconciliationService(setup_session)
            ar_proposal = await ar_reconciliation.propose(
                organization_id,
                context["actor_id"],
                context["bank_account_id"],
                ar_transaction_id,
                receipt_id,
                f"cross-domain-ar-proposal-{suffix}",
            )
            ar_confirmation = await ar_reconciliation.confirm(
                organization_id,
                confirmer_id,
                context["bank_account_id"],
                ar_transaction_id,
                ar_proposal["id"],
                f"cross-domain-ar-confirm-{suffix}",
            )

            supplier_id = f"cross-domain-supplier-{suffix}"
            ap_bank_ledger_account_id = f"cross-domain-ap-bank-ledger-{suffix}"
            ap_bank_account_id = f"cross-domain-ap-bank-{suffix}"
            payment_id = f"cross-domain-payment-{suffix}"
            payment_reference = f"AP-CROSS-DOMAIN-{suffix[:12].upper()}"
            ap_import_id = f"cross-domain-ap-import-{suffix}"
            ap_transaction_id = f"cross-domain-ap-transaction-{suffix}"
            ap_external_id = f"AP-CROSS-DOMAIN-EXT-{suffix[:12].upper()}"
            ap_source_content = f"temporary AP statement bytes {suffix}".encode("utf-8")
            ap_content_hash = hashlib.sha256(ap_source_content).hexdigest()
            ap_row_hash = hashlib.sha256(
                f"temporary AP statement row {suffix}".encode("utf-8")
            ).hexdigest()

            await setup_session.execute(
                text(
                    """
                    INSERT INTO suppliers (
                        id, organization_id, code, legal_name, is_active, created_by, updated_by
                    ) VALUES (
                        :id, :organization_id, :code, 'Temporary cross-domain supplier',
                        TRUE, :actor_id, :actor_id
                    )
                    """
                ),
                {
                    "id": supplier_id,
                    "organization_id": organization_id,
                    "code": f"CD{suffix[:10].upper()}",
                    "actor_id": context["actor_id"],
                },
            )
            await setup_session.execute(
                text(
                    """
                    INSERT INTO accounts (
                        id, organization_id, code, name, is_active,
                        account_type, level, path
                    ) VALUES (
                        :id, :organization_id, :code, 'Temporary AP bank ledger account',
                        TRUE, 'ASSET', 1, '/TEST/CROSS-DOMAIN/AP-BANK/'
                    )
                    """
                ),
                {
                    "id": ap_bank_ledger_account_id,
                    "organization_id": organization_id,
                    "code": f"AP{suffix[:10].upper()}",
                },
            )
            await setup_session.execute(
                text(
                    """
                    INSERT INTO treasury_bank_accounts (
                        id, organization_id, ledger_account_id, bank_name,
                        account_name, currency_code, is_active, created_by
                    ) VALUES (
                        :id, :organization_id, :ledger_account_id, 'Integration bank',
                        'Temporary AP account', 'XAF', TRUE, :actor_id
                    )
                    """
                ),
                {
                    "id": ap_bank_account_id,
                    "organization_id": organization_id,
                    "ledger_account_id": ap_bank_ledger_account_id,
                    "actor_id": context["actor_id"],
                },
            )
            await setup_session.execute(
                text(
                    """
                    INSERT INTO supplier_payments (
                        id, organization_id, supplier_id, payment_reference, payment_date,
                        currency_code, amount, payment_method, idempotency_key, created_by
                    ) VALUES (
                        :id, :organization_id, :supplier_id, :payment_reference, :payment_date,
                        'XAF', :amount, 'BANK_TRANSFER', :idempotency_key, :actor_id
                    )
                    """
                ),
                {
                    "id": payment_id,
                    "organization_id": organization_id,
                    "supplier_id": supplier_id,
                    "payment_reference": payment_reference,
                    "payment_date": bank_date,
                    "amount": amount,
                    "idempotency_key": f"cross-domain-payment-key-{suffix}",
                    "actor_id": context["actor_id"],
                },
            )
            await setup_session.execute(
                text(
                    """
                    INSERT INTO bank_statement_imports (
                        id, organization_id, treasury_bank_account_id, imported_by_user_id,
                        idempotency_key, content_hash, source_filename, source_content,
                        source_size_bytes, format_version, row_count, imported_count,
                        duplicate_count, status
                    ) VALUES (
                        :id, :organization_id, :bank_account_id, :actor_id, :idempotency_key,
                        :content_hash, 'temporary-ap-cross-domain.csv', :source_content,
                        :source_size_bytes, 'CSV_V1', 1, 1, 0, 'COMPLETED'
                    )
                    """
                ),
                {
                    "id": ap_import_id,
                    "organization_id": organization_id,
                    "bank_account_id": ap_bank_account_id,
                    "actor_id": context["actor_id"],
                    "idempotency_key": f"cross-domain-ap-import-key-{suffix}",
                    "content_hash": ap_content_hash,
                    "source_content": ap_source_content,
                    "source_size_bytes": len(ap_source_content),
                },
            )
            await setup_session.execute(
                text(
                    """
                    INSERT INTO bank_transactions (
                        id, organization_id, treasury_bank_account_id, source_import_id,
                        transaction_date, value_date, amount, description, reference,
                        external_id, row_hash
                    ) VALUES (
                        :id, :organization_id, :bank_account_id, :import_id,
                        :transaction_date, NULL, :amount, 'Temporary AP debit',
                        :reference, :external_id, :row_hash
                    )
                    """
                ),
                {
                    "id": ap_transaction_id,
                    "organization_id": organization_id,
                    "bank_account_id": ap_bank_account_id,
                    "import_id": ap_import_id,
                    "transaction_date": bank_date,
                    "amount": -amount,
                    "reference": payment_reference,
                    "external_id": ap_external_id,
                    "row_hash": ap_row_hash,
                },
            )
            await setup_session.execute(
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
                    "id": f"cross-domain-ap-line-{suffix}",
                    "organization_id": organization_id,
                    "import_id": ap_import_id,
                    "external_id": ap_external_id,
                    "transaction_id": ap_transaction_id,
                    "row_hash": ap_row_hash,
                },
            )

            ap_reconciliation = SupplierPaymentReconciliationService(setup_session)
            ap_proposal = await ap_reconciliation.propose(
                organization_id,
                context["actor_id"],
                payment_id,
                ap_transaction_id,
                f"cross-domain-ap-proposal-{suffix}",
            )
            ap_confirmation = await ap_reconciliation.confirm(
                organization_id,
                confirmer_id,
                payment_id,
                ap_transaction_id,
                ap_proposal["id"],
                f"cross-domain-ap-confirm-{suffix}",
            )

            fiscal_year_id = f"cross-domain-year-{suffix}"
            fiscal_period_id = f"cross-domain-period-{suffix}"
            await setup_session.execute(
                text(
                    """
                    INSERT INTO fiscal_years (
                        id, name, start_date, end_date, organization_id, status,
                        created_at, updated_at
                    ) VALUES (
                        :id, 'FY-2026', '2026-01-01', '2026-12-31',
                        :organization_id, 'OPEN', NOW(), NOW()
                    )
                    """
                ),
                {"id": fiscal_year_id, "organization_id": organization_id},
            )
            await setup_session.execute(
                text(
                    """
                    INSERT INTO fiscal_periods (
                        id, name, start_date, end_date, status, fiscal_year_id,
                        organization_id, created_at, updated_at
                    ) VALUES (
                        :id, 'November-2026', '2026-11-01', '2026-11-30', 'OPEN',
                        :fiscal_year_id, :organization_id, NOW(), NOW()
                    )
                    """
                ),
                {
                    "id": fiscal_period_id,
                    "fiscal_year_id": fiscal_year_id,
                    "organization_id": organization_id,
                },
            )
            poster_id = await add_matching_actor(
                setup_session,
                organization_id,
                f"{suffix}-cross-domain-poster",
                role="ACCOUNTANT",
            )
            journal_entry = await JournalEntryService(setup_session).create(
                organization_id,
                context["actor_id"],
                JournalEntryCreate(
                    fiscal_period_id=fiscal_period_id,
                    entry_date=bank_date,
                    reference=f"CD-{suffix[:12].upper()}",
                    description="Temporary cross-domain ledger-link concurrency fixture",
                    idempotency_key=f"cross-domain-journal-{suffix}",
                    lines=[
                        JournalEntryLineCreate(
                            account_id=ar_bank_ledger_account_id,
                            debit=amount,
                            credit=Decimal("0.00"),
                        ),
                        JournalEntryLineCreate(
                            account_id=ap_bank_ledger_account_id,
                            debit=Decimal("0.00"),
                            credit=amount,
                        ),
                    ],
                ),
            )
            await JournalEntryService(setup_session).post(
                organization_id,
                journal_entry.id,
                poster_id,
            )
            await setup_session.commit()

        lock_session = session_factory()
        lock_backend_pid = int(
            await lock_session.scalar(text("SELECT pg_backend_pid()"))
        )
        await lock_session.execute(
            text(
                """
                SELECT id FROM journal_entries
                 WHERE organization_id = :organization_id
                   AND id = :journal_entry_id
                 FOR UPDATE
                """
            ),
            {
                "organization_id": organization_id,
                "journal_entry_id": journal_entry.id,
            },
        )

        start = asyncio.Event()
        ready: asyncio.Queue[tuple[str, int]] = asyncio.Queue()

        async def link_customer_receipt():
            async with session_factory() as session:
                backend_pid = int(await session.scalar(text("SELECT pg_backend_pid()")))
                await ready.put(("customer", backend_pid))
                await start.wait()
                try:
                    result = await CustomerReceiptLedgerLinkService(session).link_posted_entry(
                        organization_id,
                        context["actor_id"],
                        context["bank_account_id"],
                        ar_transaction_id,
                        ar_confirmation["id"],
                        journal_entry.id,
                        f"cross-domain-ar-link-{suffix}",
                    )
                    return "customer", backend_pid, result
                except HTTPException as exc:
                    return "customer", backend_pid, exc.status_code

        async def link_supplier_payment():
            async with session_factory() as session:
                backend_pid = int(await session.scalar(text("SELECT pg_backend_pid()")))
                await ready.put(("supplier", backend_pid))
                await start.wait()
                try:
                    result = await SupplierPaymentLedgerLinkService(session).link_posted_entry(
                        organization_id,
                        context["actor_id"],
                        payment_id,
                        ap_transaction_id,
                        ap_confirmation["id"],
                        journal_entry.id,
                        f"cross-domain-ap-link-{suffix}",
                    )
                    return "supplier", backend_pid, result
                except HTTPException as exc:
                    return "supplier", backend_pid, exc.status_code

        tasks = [
            asyncio.create_task(link_customer_receipt()),
            asyncio.create_task(link_supplier_payment()),
        ]
        ready_items = [await asyncio.wait_for(ready.get(), timeout=8) for _ in range(2)]
        assert {name for name, _ in ready_items} == {"customer", "supplier"}
        backend_pids = [pid for _, pid in ready_items]
        assert len(set(backend_pids)) == 2
        assert lock_backend_pid not in backend_pids

        start.set()
        deadline = asyncio.get_running_loop().time() + 10
        blockers_by_pid: dict[int, list[int]] = {}
        async with session_factory() as observer:
            while asyncio.get_running_loop().time() < deadline:
                blockers_by_pid.clear()
                for backend_pid in backend_pids:
                    wait_state = (
                        await observer.execute(
                            text(
                                """
                                SELECT wait_event_type, pg_blocking_pids(pid) AS blocking_pids
                                  FROM pg_stat_activity
                                 WHERE pid = :pid
                                """
                            ),
                            {"pid": backend_pid},
                        )
                    ).mappings().one_or_none()
                    if (
                        wait_state is not None
                        and wait_state["wait_event_type"] == "Lock"
                    ):
                        blockers_by_pid[backend_pid] = list(wait_state["blocking_pids"] or [])
                all_waiting_on_same_lock_queue = (
                    set(blockers_by_pid) == set(backend_pids)
                    and lock_backend_pid
                    in {blocker for blockers in blockers_by_pid.values() for blocker in blockers}
                    and all(
                        any(
                            blocker == lock_backend_pid or blocker in backend_pids
                            for blocker in blockers_by_pid[backend_pid]
                        )
                        for backend_pid in backend_pids
                    )
                )
                if all_waiting_on_same_lock_queue:
                    break
                await asyncio.sleep(0.02)

        assert (
            set(blockers_by_pid) == set(backend_pids)
            and lock_backend_pid
            in {blocker for blockers in blockers_by_pid.values() for blocker in blockers}
            and all(
                any(
                    blocker == lock_backend_pid or blocker in backend_pids
                    for blocker in blockers_by_pid[backend_pid]
                )
                for backend_pid in backend_pids
            )
        ), (
            "Both domain services must be waiting in the same journal_entries "
            f"lock queue before either insert is allowed; observed blockers={blockers_by_pid}"
        )
        await lock_session.commit()
        lock_released = True

        outcomes = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True),
            timeout=30,
        )
        unexpected = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        assert not unexpected, unexpected
        successes = [
            outcome for outcome in outcomes
            if isinstance(outcome, tuple) and isinstance(outcome[2], dict)
        ]
        conflicts = [
            outcome for outcome in outcomes
            if isinstance(outcome, tuple) and outcome[2] == 409
        ]
        assert len(successes) == 1, outcomes
        assert len(conflicts) == 1, outcomes

        async with session_factory() as verify_session:
            customer_link_count = await verify_session.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM bank_reconciliation_ledger_links
                     WHERE organization_id = :organization_id
                       AND journal_entry_id = :journal_entry_id
                    """
                ),
                {"organization_id": organization_id, "journal_entry_id": journal_entry.id},
            )
            supplier_link_count = await verify_session.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM supplier_payment_bank_reconciliation_ledger_links
                     WHERE organization_id = :organization_id
                       AND journal_entry_id = :journal_entry_id
                    """
                ),
                {"organization_id": organization_id, "journal_entry_id": journal_entry.id},
            )
            customer_audit_count = await verify_session.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM audit_logs
                     WHERE organization_id = :organization_id
                       AND action = 'BANK_RECONCILIATION_LEDGER_LINKED'
                    """
                ),
                {"organization_id": organization_id},
            )
            supplier_audit_count = await verify_session.scalar(
                text(
                    """
                    SELECT COUNT(*) FROM audit_logs
                     WHERE organization_id = :organization_id
                       AND action = 'SUPPLIER_PAYMENT_BANK_RECONCILIATION_LEDGER_LINKED'
                    """
                ),
                {"organization_id": organization_id},
            )
            audit_valid, _ = await AuditLogRepository(
                verify_session
            ).inspect_organization_chain(organization_id)

        assert customer_link_count + supplier_link_count == 1
        assert customer_audit_count + supplier_audit_count == 1
        assert audit_valid is True
        if customer_link_count == 1:
            assert supplier_link_count == 0
            assert customer_audit_count == 1
            assert supplier_audit_count == 0
            assert successes[0][0] == "customer"
        else:
            assert customer_link_count == 0
            assert supplier_link_count == 1
            assert customer_audit_count == 0
            assert supplier_audit_count == 1
            assert successes[0][0] == "supplier"
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if lock_session is not None:
            if not lock_released:
                try:
                    await lock_session.rollback()
                except Exception:
                    pass
            await lock_session.close()
        if organization_id is not None:
            await cleanup_committed_test_tenant(engine, organization_id)
        await engine.dispose()


@pytest.mark.asyncio
async def test_customer_reconciliation_events_and_ledger_links_obey_closed_period_lock():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        context = await create_bank_context(session, suffix)
        transaction_id = f"match-transaction-{suffix}-initial"

        # Create the fiscal period before any reconciliation event is written.
        journal_entry_id, _ = await create_journal_entry_for_bank_receipt(
            session, context, f"{suffix}-period-lock"
        )
        _, confirmation, confirmer_id = await create_confirmed_receipt_match(
            session, context, suffix
        )
        linker_id = await add_matching_actor(
            session,
            context["organization_id"],
            f"{suffix}-period-lock-linker",
            role="ACCOUNTANT",
        )

        from app.schemas.accounting.fiscal_period_close_run import (
            FiscalPeriodCloseRunCreate,
            FiscalPeriodCloseRunDecision,
        )
        from app.services.accounting.fiscal_period_close_run_service import (
            FiscalPeriodCloseRunService,
        )
        from app.services.accounting.fiscal_period_service import FiscalPeriodService

        owner_id = await add_matching_actor(
            session,
            context["organization_id"],
            f"{suffix}-period-close-owner",
            role="OWNER",
        )
        reconciliation_service = CustomerReceiptReconciliationService(session)
        link_service = CustomerReceiptLedgerLinkService(session)
        link = await link_service.link_posted_entry(
            context["organization_id"],
            linker_id,
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
            journal_entry_id,
            f"ledger-link-{suffix}-period-lock",
        )

        close_service = FiscalPeriodCloseRunService(session)
        close_run = await close_service.create(
            context["organization_id"],
            f"ledger-link-period-{context['organization_id']}",
            context["actor_id"],
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )
        approved = await close_service.decide(
            context["organization_id"],
            close_run.snapshot.period_id,
            close_run.id,
            confirmer_id,
            FiscalPeriodCloseRunDecision(
                request_id=uuid4(),
                approve=True,
                reason="Independent sign-off for the customer reconciliation period-lock contract",
                acknowledge_review_items=True,
            ),
        )
        assert approved.status == "APPROVED"
        await FiscalPeriodService(session).close_period(
            context["organization_id"],
            close_run.snapshot.period_id,
            owner_id,
        )
        # Preserve the CLOSED transition across service-level rollback savepoints.
        await session.commit()

        # Exact retries remain read-only and are available after close.
        confirmation_retry = await reconciliation_service.confirm(
            context["organization_id"],
            confirmer_id,
            context["bank_account_id"],
            transaction_id,
            confirmation["previous_event_id"],
            f"confirm-ledger-link-{suffix}",
        )
        assert confirmation_retry["id"] == confirmation["id"]

        link_retry = await link_service.link_posted_entry(
            context["organization_id"],
            linker_id,
            context["bank_account_id"],
            transaction_id,
            confirmation["id"],
            journal_entry_id,
            f"ledger-link-{suffix}-period-lock",
        )
        assert link_retry["id"] == link["id"]

        with pytest.raises(HTTPException) as reversal_blocked:
            await reconciliation_service.reverse(
                context["organization_id"],
                context["actor_id"],
                context["bank_account_id"],
                transaction_id,
                confirmation["id"],
                f"ledger-link-{suffix}-closed-period-reversal",
                "A new reconciliation reversal must not alter a closed period",
            )
        assert reversal_blocked.value.status_code == 409
        assert reversal_blocked.value.detail == (
            "Financial source records can only be changed while their fiscal period is OPEN"
        )

        with pytest.raises(HTTPException) as link_blocked:
            await link_service.link_posted_entry(
                context["organization_id"],
                linker_id,
                context["bank_account_id"],
                transaction_id,
                confirmation["id"],
                journal_entry_id,
                f"ledger-link-{suffix}-closed-period-new-key",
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
            INSERT INTO bank_reconciliation_events (
                id, organization_id, bank_transaction_id, receipt_id,
                event_sequence, event_type, previous_event_id, actor_id,
                idempotency_key, occurred_at, reason, matching_basis, evidence_json
            ) VALUES (
                :id, :organization_id, :transaction_id, :receipt_id,
                3, 'REVERSED', :previous_event_id, :actor_id,
                :idempotency_key, NOW(), 'Direct SQL closed-period reversal', NULL, NULL
            )
            """,
            {
                "id": f"closed-period-direct-event-{suffix}",
                "organization_id": context["organization_id"],
                "transaction_id": transaction_id,
                "receipt_id": confirmation["receipt_id"],
                "previous_event_id": confirmation["id"],
                "actor_id": context["actor_id"],
                "idempotency_key": f"closed-period-direct-event-key-{suffix}",
            },
        )
        await assert_period_guard(
            """
            INSERT INTO bank_reconciliation_ledger_links (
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
                "id": f"closed-period-direct-link-{suffix}",
                "organization_id": context["organization_id"],
                "event_id": confirmation["id"],
                "journal_entry_id": journal_entry_id,
                "previous_link_id": link["id"],
                "actor_id": linker_id,
                "idempotency_key": f"closed-period-direct-link-key-{suffix}",
                "request_hash": "a" * 64,
            },
        )

        trigger_rows = await session.execute(
            text(
                """
                SELECT tgname
                  FROM pg_trigger
                 WHERE NOT tgisinternal
                   AND tgname IN (
                       'trg_00_bank_reconciliation_event_period_lock',
                       'trg_00_bank_reconciliation_ledger_link_period_lock'
                   )
                """
            )
        )
        assert {row[0] for row in trigger_rows} == {
            "trg_00_bank_reconciliation_event_period_lock",
            "trg_00_bank_reconciliation_ledger_link_period_lock",
        }
