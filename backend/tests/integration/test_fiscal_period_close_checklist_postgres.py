"""PostgreSQL contract for the Treasury extension of period close checks.

All master and movement rows are disposable fixtures inside an outer transaction
that is rolled back. The test exercises the real FiscalPeriodService queries.
"""

import hashlib
import os
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.schemas.accounting.fiscal_period import FiscalPeriodCloseChecklistResponse
from app.schemas.accounting.journal_entry import JournalEntryCreate, JournalEntryLineCreate
from app.services.accounting.fiscal_period_service import FiscalPeriodService
from app.services.accounting.journal_entry_service import JournalEntryService
from app.services.supplier_payment_reconciliation_service import SupplierPaymentReconciliationService
from app.services.treasury.customer_receipt_reconciliation_service import CustomerReceiptReconciliationService
from app.services.treasury.customer_receipt_ledger_link_service import CustomerReceiptLedgerLinkService
from app.services.invoicing.customer_receipt_service import CustomerReceiptService
from app.schemas.invoicing.customer_receipt import (
    CustomerReceiptAllocationCreate,
    CustomerReceiptAllocationReversalCreate,
    CustomerReceiptCreate,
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


async def _insert_bank_movement(
    session: AsyncSession,
    *,
    organization_id: str,
    bank_account_id: str,
    import_id: str,
    suffix: str,
    transaction_date: date,
    line_number: int,
    amount: Decimal = Decimal("125.00"),
) -> str:
    transaction_id = f"close-bank-tx-{suffix}"
    external_id = f"CLOSE-BANK-{suffix}"
    row_hash = hashlib.sha256(external_id.encode("utf-8")).hexdigest()
    await session.execute(
        text(
            """
            INSERT INTO bank_transactions (
                id, organization_id, treasury_bank_account_id, source_import_id,
                transaction_date, value_date, amount, description, reference,
                external_id, row_hash
            ) VALUES (
                :id, :organization_id, :bank_account_id, :import_id,
                :transaction_date, NULL, :amount, 'Close checklist movement',
                NULL, :external_id, :row_hash
            )
            """
        ),
        {
            "id": transaction_id,
            "organization_id": organization_id,
            "bank_account_id": bank_account_id,
            "import_id": import_id,
            "transaction_date": transaction_date,
            "amount": amount,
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
                :id, :organization_id, :import_id, :line_number,
                :external_id, :transaction_id, :row_hash, 'IMPORTED'
            )
            """
        ),
        {
            "id": f"close-bank-line-{suffix}",
            "organization_id": organization_id,
            "import_id": import_id,
            "line_number": line_number,
            "external_id": external_id,
            "transaction_id": transaction_id,
            "row_hash": row_hash,
        },
    )
    return transaction_id


async def _insert_receipt(
    session: AsyncSession,
    *,
    organization_id: str,
    customer_id: str,
    actor_id: str,
    suffix: str,
    receipt_date: date,
) -> str:
    receipt_id = f"close-receipt-{suffix}"
    await session.execute(
        text(
            """
            INSERT INTO customer_receipts (
                id, organization_id, customer_id, receipt_number,
                receipt_date, currency_code, amount, created_by
            ) VALUES (
                :id, :organization_id, :customer_id, :number,
                :receipt_date, 'XAF', 125.00, :actor_id
            )
            """
        ),
        {
            "id": receipt_id,
            "organization_id": organization_id,
            "customer_id": customer_id,
            "number": f"RCPT-{suffix}",
            "receipt_date": receipt_date,
            "actor_id": actor_id,
        },
    )
    return receipt_id


@pytest.mark.asyncio
async def test_close_checklist_reports_latest_treasury_match_state_and_ledger_link_gaps():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        organization_id = f"close-treasury-org-{suffix}"
        actor_id = f"close-treasury-user-{suffix}"
        checker_id = f"close-treasury-checker-{suffix}"
        reverser_id = f"close-treasury-reverser-{suffix}"
        poster_id = f"close-treasury-poster-{suffix}"
        linker_id = f"close-treasury-linker-{suffix}"
        account_id = f"close-treasury-ledger-account-{suffix}"
        bank_account_id = f"close-treasury-bank-account-{suffix}"
        import_id = f"close-treasury-import-{suffix}"
        customer_id = f"close-treasury-customer-{suffix}"
        supplier_id = f"close-treasury-supplier-{suffix}"
        fiscal_year_id = f"close-treasury-year-{suffix}"
        period_id = f"close-treasury-period-{suffix}"

        await session.execute(
            text(
                """
                INSERT INTO organizations (id, name, is_active, functional_currency_code)
                VALUES (:id, :name, TRUE, 'XAF')
                """
            ),
            {"id": organization_id, "name": organization_id},
        )
        for user_id, email, full_name in (
            (actor_id, f"{actor_id}@example.invalid", "Close checklist proposal actor"),
            (checker_id, f"{checker_id}@example.invalid", "Close checklist confirmation actor"),
            (reverser_id, f"{reverser_id}@example.invalid", "Close checklist reversal actor"),
            (poster_id, f"{poster_id}@example.invalid", "Close checklist journal poster"),
            (linker_id, f"{linker_id}@example.invalid", "Close checklist ledger linker"),
        ):
            await session.execute(
                text(
                    """
                    INSERT INTO users (
                        id, email, full_name, hashed_password, is_active, is_superuser
                    ) VALUES (
                        :id, :email, :full_name,
                        'not-a-real-password-hash', TRUE, FALSE
                    )
                    """
                ),
                {"id": user_id, "email": email, "full_name": full_name},
            )
            await session.execute(
                text(
                    """
                    INSERT INTO organization_memberships (
                        id, user_id, organization_id, role, is_active
                    ) VALUES (
                        :id, :user_id, :organization_id, :role, TRUE
                    )
                    """
                ),
                {
                    "id": f"membership-{user_id}",
                    "user_id": user_id,
                    "organization_id": organization_id,
                    "role": "ACCOUNTANT" if user_id in {actor_id, poster_id, linker_id} else "MANAGER",
                },
            )
        await session.execute(
            text(
                """
                INSERT INTO accounts (
                    id, organization_id, code, name, is_active,
                    account_type, level, path
                ) VALUES (
                    :id, :organization_id, :code, 'Treasury ledger account',
                    TRUE, 'ASSET', 1, '/BANK/'
                )
                """
            ),
            {
                "id": account_id,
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
                    :id, :organization_id, :code, 'Close checklist customer',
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
                INSERT INTO suppliers (
                    id, organization_id, code, legal_name, is_active,
                    created_by, updated_by
                ) VALUES (
                    :id, :organization_id, :code, 'Close checklist supplier',
                    TRUE, :actor_id, :actor_id
                )
                """
            ),
            {
                "id": supplier_id,
                "organization_id": organization_id,
                "code": f"S{suffix[:12].upper()}",
                "actor_id": actor_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO fiscal_years (
                    id, organization_id, name, start_date, end_date, status
                ) VALUES (
                    :id, :organization_id, '2026', DATE '2026-01-01',
                    DATE '2026-12-31', 'OPEN'
                )
                """
            ),
            {"id": fiscal_year_id, "organization_id": organization_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO fiscal_periods (
                    id, organization_id, fiscal_year_id, name,
                    start_date, end_date, status
                ) VALUES (
                    :id, :organization_id, :year_id, 'January 2026',
                    DATE '2026-01-01', DATE '2026-01-31', 'OPEN'
                )
                """
            ),
            {
                "id": period_id,
                "organization_id": organization_id,
                "year_id": fiscal_year_id,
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
                "ledger_account_id": account_id,
                "actor_id": actor_id,
            },
        )
        source_content = f"statement-source-{suffix}".encode("utf-8")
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
                    :source_content, :source_size_bytes,
                    'CSV_V1', 6, 6, 0, 'COMPLETED'
                )
                """
            ),
            {
                "id": import_id,
                "organization_id": organization_id,
                "bank_account_id": bank_account_id,
                "actor_id": actor_id,
                "idempotency_key": f"import-{suffix}",
                "content_hash": hashlib.sha256(source_content).hexdigest(),
                "source_content": source_content,
                "source_size_bytes": len(source_content),
            },
        )

        movement_ids = {}
        movement_specs = [
            ("no-event", date(2026, 1, 10), Decimal("125.00")),
            ("proposed", date(2026, 1, 11), Decimal("125.00")),
            ("receipt-confirmed", date(2026, 1, 12), Decimal("125.00")),
            ("payment-confirmed", date(2026, 1, 13), Decimal("-125.00")),
            ("receipt-reversed", date(2026, 1, 14), Decimal("125.00")),
            ("outside-period", date(2026, 2, 1), Decimal("125.00")),
        ]
        for index, (name, movement_date, amount) in enumerate(movement_specs, start=2):
            movement_ids[name] = await _insert_bank_movement(
                session,
                organization_id=organization_id,
                bank_account_id=bank_account_id,
                import_id=import_id,
                suffix=f"{suffix}-{name}",
                transaction_date=movement_date,
                line_number=index,
                amount=amount,
            )

        proposed_receipt_id = await _insert_receipt(
            session,
            organization_id=organization_id,
            customer_id=customer_id,
            actor_id=actor_id,
            suffix=f"{suffix}-proposed",
            receipt_date=date(2026, 1, 11),
        )
        confirmed_receipt_id = await _insert_receipt(
            session,
            organization_id=organization_id,
            customer_id=customer_id,
            actor_id=actor_id,
            suffix=f"{suffix}-confirmed",
            receipt_date=date(2026, 1, 12),
        )
        reversed_receipt_id = await _insert_receipt(
            session,
            organization_id=organization_id,
            customer_id=customer_id,
            actor_id=actor_id,
            suffix=f"{suffix}-reversed",
            receipt_date=date(2026, 1, 14),
        )
        supplier_payment_id = f"close-payment-{suffix}"
        await session.execute(
            text(
                """
                INSERT INTO supplier_payments (
                    id, organization_id, supplier_id, payment_reference,
                    payment_date, currency_code, amount, payment_method,
                    idempotency_key, created_by
                ) VALUES (
                    :id, :organization_id, :supplier_id, :reference,
                    DATE '2026-01-13', 'XAF', 125.00, 'BANK_TRANSFER',
                    :idempotency_key, :actor_id
                )
                """
            ),
            {
                "id": supplier_payment_id,
                "organization_id": organization_id,
                "supplier_id": supplier_id,
                "reference": f"PAY-{suffix}",
                "idempotency_key": f"payment-{suffix}",
                "actor_id": actor_id,
            },
        )

        receipt_reconciliation = CustomerReceiptReconciliationService(session)
        supplier_reconciliation = SupplierPaymentReconciliationService(session)

        # Leave one movement with only a PROPOSED event.
        await receipt_reconciliation.propose(
            organization_id,
            actor_id,
            bank_account_id,
            movement_ids["proposed"],
            proposed_receipt_id,
            f"receipt-proposed-{suffix}",
        )

        # Confirm a customer receipt with a distinct checker.
        receipt_proposal = await receipt_reconciliation.propose(
            organization_id,
            actor_id,
            bank_account_id,
            movement_ids["receipt-confirmed"],
            confirmed_receipt_id,
            f"receipt-confirmed-proposal-{suffix}",
        )
        receipt_confirmation = await receipt_reconciliation.confirm(
            organization_id,
            checker_id,
            bank_account_id,
            movement_ids["receipt-confirmed"],
            receipt_proposal["id"],
            f"receipt-confirmed-decision-{suffix}",
        )

        # Create and post a balanced journal, then link it to the confirmed receipt.
        counterpart_account_id = f"close-treasury-counterpart-{suffix}"
        await session.execute(
            text(
                """
                INSERT INTO accounts (
                    id, organization_id, code, name, is_active,
                    account_type, level, path
                ) VALUES (
                    :id, :organization_id, :code, 'Receipt counterpart account',
                    TRUE, 'LIABILITY', 1, '/RECEIPT/'
                )
                """
            ),
            {
                "id": counterpart_account_id,
                "organization_id": organization_id,
                "code": f"R{suffix[:12].upper()}",
            },
        )
        journal_entry = await JournalEntryService(session).create(
            organization_id,
            actor_id,
            JournalEntryCreate(
                fiscal_period_id=period_id,
                entry_date=date(2026, 1, 12),
                reference=f"RCPT-{suffix[:12].upper()}",
                description="Posted receipt journal for Treasury close checklist",
                idempotency_key=f"close-treasury-journal-{suffix}",
                lines=[
                    JournalEntryLineCreate(
                        account_id=account_id,
                        debit=Decimal("125.00"),
                        credit=Decimal("0.00"),
                    ),
                    JournalEntryLineCreate(
                        account_id=counterpart_account_id,
                        debit=Decimal("0.00"),
                        credit=Decimal("125.00"),
                    ),
                ],
            ),
        )
        await JournalEntryService(session).post(
            organization_id,
            journal_entry.id,
            poster_id,
        )
        await CustomerReceiptLedgerLinkService(session).link_posted_entry(
            organization_id,
            linker_id,
            bank_account_id,
            movement_ids["receipt-confirmed"],
            receipt_confirmation["id"],
            journal_entry.id,
            f"close-treasury-ledger-link-{suffix}",
        )

        # Reverse a previously confirmed receipt match with a third actor.
        reversed_proposal = await receipt_reconciliation.propose(
            organization_id,
            actor_id,
            bank_account_id,
            movement_ids["receipt-reversed"],
            reversed_receipt_id,
            f"receipt-reversed-proposal-{suffix}",
        )
        reversed_confirmation = await receipt_reconciliation.confirm(
            organization_id,
            checker_id,
            bank_account_id,
            movement_ids["receipt-reversed"],
            reversed_proposal["id"],
            f"receipt-reversed-confirmation-{suffix}",
        )
        await receipt_reconciliation.reverse(
            organization_id,
            reverser_id,
            bank_account_id,
            movement_ids["receipt-reversed"],
            reversed_confirmation["id"],
            f"receipt-reversed-decision-{suffix}",
            "Reversal fixture for close checklist",
        )

        # Confirm a supplier-payment debit match through its real service.
        supplier_proposal = await supplier_reconciliation.propose(
            organization_id,
            actor_id,
            supplier_payment_id,
            movement_ids["payment-confirmed"],
            f"supplier-proposal-{suffix}",
        )
        await supplier_reconciliation.confirm(
            organization_id,
            checker_id,
            supplier_payment_id,
            movement_ids["payment-confirmed"],
            supplier_proposal["id"],
            f"supplier-confirmation-{suffix}",
        )

        other_org_id = f"close-treasury-other-org-{suffix}"
        other_actor_id = f"close-treasury-other-user-{suffix}"
        other_account_id = f"close-treasury-other-ledger-{suffix}"
        other_bank_account_id = f"close-treasury-other-bank-{suffix}"
        other_import_id = f"close-treasury-other-import-{suffix}"
        await session.execute(
            text(
                "INSERT INTO organizations (id, name, is_active, functional_currency_code) VALUES (:id, :name, TRUE, 'XAF')"
            ),
            {"id": other_org_id, "name": other_org_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO users (
                    id, email, full_name, hashed_password, is_active, is_superuser
                ) VALUES (
                    :id, :email, 'Other tenant integration actor',
                    'not-a-real-password-hash', TRUE, FALSE
                )
                """
            ),
            {"id": other_actor_id, "email": f"{other_actor_id}@example.invalid"},
        )
        await session.execute(
            text(
                """
                INSERT INTO organization_memberships (
                    id, user_id, organization_id, role, is_active
                ) VALUES (
                    :id, :user_id, :organization_id, 'ACCOUNTANT', TRUE
                )
                """
            ),
            {
                "id": f"other-membership-{suffix}",
                "user_id": other_actor_id,
                "organization_id": other_org_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO accounts (
                    id, organization_id, code, name, is_active,
                    account_type, level, path
                ) VALUES (
                    :id, :organization_id, :code, 'Other tenant bank ledger',
                    TRUE, 'ASSET', 1, '/BANK/'
                )
                """
            ),
            {
                "id": other_account_id,
                "organization_id": other_org_id,
                "code": f"O{suffix[:12].upper()}",
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO treasury_bank_accounts (
                    id, organization_id, ledger_account_id, bank_name,
                    account_name, currency_code, is_active, created_by
                ) VALUES (
                    :id, :organization_id, :ledger_account_id, 'Other bank',
                    'Other tenant account', 'XAF', TRUE, :actor_id
                )
                """
            ),
            {
                "id": other_bank_account_id,
                "organization_id": other_org_id,
                "ledger_account_id": other_account_id,
                "actor_id": other_actor_id,
            },
        )
        other_source_content = f"other-statement-source-{suffix}".encode("utf-8")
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
                    :idempotency_key, :content_hash, 'other.csv',
                    :source_content, :source_size_bytes,
                    'CSV_V1', 1, 1, 0, 'COMPLETED'
                )
                """
            ),
            {
                "id": other_import_id,
                "organization_id": other_org_id,
                "bank_account_id": other_bank_account_id,
                "actor_id": other_actor_id,
                "idempotency_key": f"other-import-{suffix}",
                "content_hash": hashlib.sha256(other_source_content).hexdigest(),
                "source_content": other_source_content,
                "source_size_bytes": len(other_source_content),
            },
        )
        await _insert_bank_movement(
            session,
            organization_id=other_org_id,
            bank_account_id=other_bank_account_id,
            import_id=other_import_id,
            suffix=f"{suffix}-other-tenant",
            transaction_date=date(2026, 1, 15),
            line_number=2,
        )

        await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        audit_count_before = await session.scalar(
            text("SELECT count(*) FROM audit_logs WHERE organization_id = :organization_id"),
            {"organization_id": organization_id},
        )

        checklist = await FiscalPeriodService(session).close_checklist(
            organization_id,
            period_id,
        )
        response = FiscalPeriodCloseChecklistResponse.model_validate(checklist)
        checks = {check.code: check for check in response.checks}
        audit_count_after = await session.scalar(
            text("SELECT count(*) FROM audit_logs WHERE organization_id = :organization_id"),
            {"organization_id": organization_id},
        )

        assert response.ledger_gate_passed is True
        assert response.review_required is True
        assert checks["BANK_TRANSACTIONS_WITHOUT_ACTIVE_CONFIRMED_MATCH"].count == 3
        assert checks["CONFIRMED_BANK_MATCHES_WITHOUT_POSTED_LEDGER_LINK"].count == 1
        assert checks["BANK_TRANSACTIONS_WITHOUT_ACTIVE_CONFIRMED_MATCH"].scope == "TREASURY"
        assert checks["CONFIRMED_BANK_MATCHES_WITHOUT_POSTED_LEDGER_LINK"].scope == "TREASURY"
        assert checks["BANK_TRANSACTIONS_WITHOUT_ACTIVE_CONFIRMED_MATCH"].blocks_close is False
        assert checks["CONFIRMED_BANK_MATCHES_WITHOUT_POSTED_LEDGER_LINK"].blocks_close is False
        assert response.status.value == "OPEN"
        assert audit_count_after == audit_count_before

@pytest.mark.asyncio
async def test_close_checklist_reads_all_controls_in_one_postgresql_statement_snapshot():
    """Every checklist section must be evaluated by one PostgreSQL SELECT."""
    from sqlalchemy import event

    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        suffix = uuid4().hex
        organization_id = f"close-snapshot-org-{suffix}"
        fiscal_year_id = f"close-snapshot-year-{suffix}"
        period_id = f"close-snapshot-period-{suffix}"

        await session.execute(
            text(
                """
                INSERT INTO organizations (id, name, is_active, functional_currency_code)
                VALUES (:id, :name, TRUE, 'XAF')
                """
            ),
            {"id": organization_id, "name": organization_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO fiscal_years (
                    id, organization_id, name, start_date, end_date, status
                ) VALUES (
                    :id, :organization_id, '2026', DATE '2026-01-01',
                    DATE '2026-12-31', 'OPEN'
                )
                """
            ),
            {"id": fiscal_year_id, "organization_id": organization_id},
        )
        await session.execute(
            text(
                """
                INSERT INTO fiscal_periods (
                    id, organization_id, fiscal_year_id, name,
                    start_date, end_date, status
                ) VALUES (
                    :id, :organization_id, :year_id, 'January 2026',
                    DATE '2026-01-01', DATE '2026-01-31', 'OPEN'
                )
                """
            ),
            {
                "id": period_id,
                "organization_id": organization_id,
                "year_id": fiscal_year_id,
            },
        )

        ar_creator_id = f"close-ar-creator-{suffix}"
        ar_issuer_id = f"close-ar-issuer-{suffix}"
        ar_reverser_id = f"close-ar-reverser-{suffix}"
        ar_customer_id = f"close-ar-customer-{suffix}"
        for user_id, role in (
            (ar_creator_id, "ACCOUNTANT"),
            (ar_issuer_id, "MANAGER"),
            (ar_reverser_id, "MANAGER"),
        ):
            await session.execute(
                text(
                    """
                    INSERT INTO users (
                        id, email, full_name, hashed_password, is_active, is_superuser
                    ) VALUES (
                        :id, :email, :full_name,
                        'not-a-real-password-hash', TRUE, FALSE
                    )
                    """
                ),
                {
                    "id": user_id,
                    "email": f"{user_id}@example.invalid",
                    "full_name": "AR close checklist integration actor",
                },
            )
            await session.execute(
                text(
                    """
                    INSERT INTO organization_memberships (
                        id, user_id, organization_id, role, is_active
                    ) VALUES (
                        :id, :user_id, :organization_id, :role, TRUE
                    )
                    """
                ),
                {
                    "id": f"membership-{user_id}",
                    "user_id": user_id,
                    "organization_id": organization_id,
                    "role": role,
                },
            )
        await session.execute(
            text(
                """
                INSERT INTO customers (
                    id, organization_id, code, legal_name, is_active,
                    created_by, updated_by
                ) VALUES (
                    :id, :organization_id, :code, 'AR close checklist customer',
                    TRUE, :actor_id, :actor_id
                )
                """
            ),
            {
                "id": ar_customer_id,
                "organization_id": organization_id,
                "code": f"AR{suffix[:12].upper()}",
                "actor_id": ar_creator_id,
            },
        )

        invoice_rows = [
            ("ar-draft", date(2026, 1, 10), "DRAFT", None, None, ar_creator_id),
            (
                "ar-reversed",
                date(2026, 1, 11),
                "ISSUED",
                ar_issuer_id,
                datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc),
                ar_issuer_id,
            ),
            (
                "ar-full",
                date(2026, 1, 12),
                "ISSUED",
                ar_issuer_id,
                datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc),
                ar_issuer_id,
            ),
            (
                "ar-partial",
                date(2026, 1, 13),
                "ISSUED",
                ar_issuer_id,
                datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc),
                ar_issuer_id,
            ),
        ]
        for (
            invoice_key,
            invoice_date,
            invoice_status,
            issued_by,
            issued_at,
            updated_by,
        ) in invoice_rows:
            await session.execute(
                text(
                    """
                    INSERT INTO customer_invoices (
                        id, organization_id, customer_id, invoice_number,
                        invoice_date, due_date, currency_code, subtotal,
                        tax_amount, total_amount, status, issued_at, issued_by,
                        created_by, updated_by
                    ) VALUES (
                        :id, :organization_id, :customer_id, :invoice_number,
                        :invoice_date, :due_date, 'XAF', 100.00,
                        0.00, 100.00, :status, :issued_at, :issued_by,
                        :created_by, :updated_by
                    )
                    """
                ),
                {
                    "id": f"close-ar-invoice-{invoice_key}-{suffix}",
                    "organization_id": organization_id,
                    "customer_id": ar_customer_id,
                    "invoice_number": f"{invoice_key.upper()}-{suffix[:8]}",
                    "invoice_date": invoice_date,
                    "due_date": date(2026, 2, 15),
                    "status": invoice_status,
                    "issued_at": issued_at,
                    "issued_by": issued_by,
                    "created_by": ar_creator_id,
                    "updated_by": updated_by,
                },
            )

        ar_service = CustomerReceiptService(session)
        receipt_ids = {}
        for receipt_key, receipt_date, amount in (
            ("unallocated", date(2026, 1, 15), Decimal("100.00")),
            ("reversed", date(2026, 1, 16), Decimal("100.00")),
            ("full", date(2026, 1, 17), Decimal("100.00")),
            ("partial", date(2026, 1, 18), Decimal("100.00")),
            ("outside", date(2026, 2, 1), Decimal("50.00")),
        ):
            receipt = await ar_service.create(
                organization_id,
                ar_creator_id,
                CustomerReceiptCreate(
                    customer_id=ar_customer_id,
                    receipt_number=f"AR-{receipt_key.upper()}-{suffix[:8]}",
                    receipt_date=receipt_date,
                    currency_code="XAF",
                    amount=amount,
                ),
            )
            receipt_ids[receipt_key] = receipt["id"]

        reversed_allocation = await ar_service.allocate(
            organization_id,
            ar_creator_id,
            receipt_ids["reversed"],
            CustomerReceiptAllocationCreate(
                invoice_id=f"close-ar-invoice-ar-reversed-{suffix}",
                amount=Decimal("100.00"),
                idempotency_key=f"close-ar-reversed-allocation-{suffix}",
            ),
        )
        await ar_service.reverse_allocation(
            organization_id,
            ar_reverser_id,
            receipt_ids["reversed"],
            reversed_allocation.id,
            CustomerReceiptAllocationReversalCreate(
                reason="Integration fixture reversal for close checklist"
            ),
        )
        await ar_service.allocate(
            organization_id,
            ar_creator_id,
            receipt_ids["full"],
            CustomerReceiptAllocationCreate(
                invoice_id=f"close-ar-invoice-ar-full-{suffix}",
                amount=Decimal("100.00"),
                idempotency_key=f"close-ar-full-allocation-{suffix}",
            ),
        )
        await ar_service.allocate(
            organization_id,
            ar_creator_id,
            receipt_ids["partial"],
            CustomerReceiptAllocationCreate(
                invoice_id=f"close-ar-invoice-ar-partial-{suffix}",
                amount=Decimal("40.00"),
                idempotency_key=f"close-ar-partial-allocation-{suffix}",
            ),
        )

        select_statements = []

        def capture_select(_connection, _cursor, statement, _parameters, _context, _executemany):
            if statement.lstrip().lower().startswith("select"):
                select_statements.append(statement)

        bind = session.get_bind()
        event.listen(bind, "before_cursor_execute", capture_select)
        try:
            checklist = await FiscalPeriodService(session).close_checklist(
                organization_id,
                period_id,
            )
        finally:
            event.remove(bind, "before_cursor_execute", capture_select)

        assert len(select_statements) == 1
        assert checklist["period_id"] == period_id
        assert checklist["ledger_gate_passed"] is True
        assert checklist["review_required"] is True
        checks = {check["code"]: check for check in checklist["checks"]}
        assert checks["DRAFT_CUSTOMER_INVOICES"]["count"] == 1
        assert checks["ISSUED_CUSTOMER_INVOICES_WITHOUT_POSTED_JOURNAL"]["count"] == 3
        assert checks["ISSUED_CUSTOMER_INVOICES_POSTED_OUTSIDE_PERIOD"]["count"] == 0
        assert checks["CUSTOMER_RECEIPTS_WITH_UNAPPLIED_BALANCE"]["count"] == 3
        assert checks["DRAFT_CUSTOMER_INVOICES"]["scope"] == "ACCOUNTS_RECEIVABLE"
        assert checks["CUSTOMER_RECEIPTS_WITH_UNAPPLIED_BALANCE"]["scope"] == "ACCOUNTS_RECEIVABLE"
        assert checks["DRAFT_CUSTOMER_INVOICES"]["blocks_close"] is False
        assert checks["CUSTOMER_RECEIPTS_WITH_UNAPPLIED_BALANCE"]["blocks_close"] is False
        assert all(
            check["passed"] for check in checklist["checks"]
            if check["severity"] == "BLOCKER"
        )

