import hashlib
import os
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.accounting.account import Account
from app.models.audit.audit_log import AuditLog
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_statement_import import BankStatementImport, BankStatementImportLine
from app.models.treasury.bank_transaction import BankTransaction
from app.models.user import User
from app.schemas.treasury.bank_statement_import import BankStatementSourceIntegrityStatus
from app.schemas.treasury.statement_balance_position import StatementBalanceStatus
from app.services.treasury.bank_statement_import_service import BankStatementImportService
from app.services.treasury.statement_balance_position_service import (
    TreasuryStatementBalancePositionService,
)


@pytest.mark.asyncio
async def test_statement_balance_position_query_runs_on_postgres_without_cross_currency_summing():
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    url = URL.create(
        "postgresql+asyncpg",
        username=os.getenv("POSTGRES_USER", "fip_runtime_ci"),
        password=os.getenv("POSTGRES_PASSWORD", ""),
        host=server,
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            outer_transaction = await connection.begin()
            session = AsyncSession(
                bind=connection,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            try:
                suffix = uuid4().hex
                organization = Organization(
                    name=f"Statement balance PostgreSQL {suffix}",
                    is_active=True,
                )
                actor = User(
                    email=f"statement-balance-{suffix}@example.invalid",
                    full_name="Statement balance PostgreSQL actor",
                    hashed_password="not-a-real-password-hash",
                    is_active=True,
                    is_superuser=False,
                )
                session.add_all([organization, actor])
                await session.flush()
                session.add(
                    OrganizationMembership(
                        user_id=actor.id,
                        organization_id=organization.id,
                        role="ACCOUNTANT",
                        is_active=True,
                    )
                )

                xaf_ledger = Account(
                    organization_id=organization.id,
                    code=f"XAF-{suffix[:10].upper()}",
                    name="XAF bank ledger",
                    is_active=True,
                    account_type="ASSET",
                    level=1,
                    path="/XAF/",
                )
                usd_ledger = Account(
                    organization_id=organization.id,
                    code=f"USD-{suffix[:10].upper()}",
                    name="USD bank ledger",
                    is_active=True,
                    account_type="ASSET",
                    level=1,
                    path="/USD/",
                )
                session.add_all([xaf_ledger, usd_ledger])
                await session.flush()

                xaf_bank = TreasuryBankAccount(
                    organization_id=organization.id,
                    ledger_account_id=xaf_ledger.id,
                    bank_name="Integration bank",
                    account_name="XAF operating account",
                    currency_code="XAF",
                    is_active=True,
                    created_by=actor.id,
                )
                usd_bank = TreasuryBankAccount(
                    organization_id=organization.id,
                    ledger_account_id=usd_ledger.id,
                    bank_name="Integration bank",
                    account_name="USD reserve account",
                    currency_code="USD",
                    is_active=True,
                    created_by=actor.id,
                )
                session.add_all([xaf_bank, usd_bank])
                await session.flush()

                source_bytes = b"rollback-scoped statement evidence"
                content_hash = hashlib.sha256(source_bytes).hexdigest()
                row_hash = hashlib.sha256(b"rollback-scoped statement row").hexdigest()
                statement_import = BankStatementImport(
                    organization_id=organization.id,
                    treasury_bank_account_id=xaf_bank.id,
                    imported_by_user_id=actor.id,
                    idempotency_key=f"statement-position-{suffix}",
                    content_hash=content_hash,
                    source_filename="integration.csv",
                    source_content=source_bytes,
                    source_size_bytes=len(source_bytes),
                    format_version="CSV_V2",
                    opening_balance=Decimal("100.00"),
                    closing_balance=Decimal("110.00"),
                    row_count=1,
                    imported_count=1,
                    duplicate_count=0,
                    status="COMPLETED",
                )
                session.add(statement_import)
                await session.flush()

                transaction = BankTransaction(
                    organization_id=organization.id,
                    treasury_bank_account_id=xaf_bank.id,
                    source_import_id=statement_import.id,
                    transaction_date=date(2026, 11, 30),
                    value_date=None,
                    amount=Decimal("10.00"),
                    running_balance=Decimal("110.00"),
                    description="Integration statement movement",
                    reference=None,
                    external_id=f"TX-{suffix[:12]}",
                    row_hash=row_hash,
                )
                session.add(transaction)
                await session.flush()
                session.add(
                    BankStatementImportLine(
                        organization_id=organization.id,
                        statement_import_id=statement_import.id,
                        line_number=3,
                        external_id=transaction.external_id,
                        bank_transaction_id=transaction.id,
                        row_hash=row_hash,
                        status="IMPORTED",
                    )
                )
                await session.flush()

                legacy_source_bytes = (
                    b"record_type,external_id,transaction_date,value_date,amount,running_balance,description,reference\n"
                    b"OPENING_BALANCE,,,,989.00,,,\n"
                    b"TRANSACTION,USD-LEGACY-001,2026-11-30,,10.00,999.00,Statement movement,\n"
                    b"CLOSING_BALANCE,,,,999.00,,,\n"
                )
                legacy_import = BankStatementImport(
                    organization_id=organization.id,
                    treasury_bank_account_id=usd_bank.id,
                    imported_by_user_id=actor.id,
                    idempotency_key=f"legacy-without-source-{suffix}",
                    content_hash=hashlib.sha256(legacy_source_bytes).hexdigest(),
                    source_filename="legacy.csv",
                    source_content=None,
                    source_size_bytes=None,
                    format_version="CSV_V2",
                    opening_balance=Decimal("989.00"),
                    closing_balance=Decimal("999.00"),
                    row_count=1,
                    imported_count=1,
                    duplicate_count=0,
                    status="COMPLETED",
                )
                session.add(legacy_import)
                await session.flush()
                legacy_transaction = BankTransaction(
                    organization_id=organization.id,
                    treasury_bank_account_id=usd_bank.id,
                    source_import_id=legacy_import.id,
                    transaction_date=date(2026, 11, 30),
                    value_date=None,
                    amount=Decimal("10.00"),
                    running_balance=Decimal("999.00"),
                    description="Legacy statement movement",
                    reference=None,
                    external_id="USD-LEGACY-001",
                    row_hash=hashlib.sha256(b"usd-legacy-row").hexdigest(),
                )
                session.add(legacy_transaction)
                await session.flush()
                session.add(
                    BankStatementImportLine(
                        organization_id=organization.id,
                        statement_import_id=legacy_import.id,
                        line_number=3,
                        external_id=legacy_transaction.external_id,
                        bank_transaction_id=legacy_transaction.id,
                        row_hash=legacy_transaction.row_hash,
                        status="IMPORTED",
                    )
                )
                await session.flush()

                position = await TreasuryStatementBalancePositionService(
                    session
                ).get_position(organization.id)
                by_currency = {
                    item.currency_code: item for item in position.currency_totals
                }
                by_account = {
                    item.bank_account_id: item for item in position.accounts
                }

                assert position.active_bank_accounts == 2
                assert position.accounts_with_balance == 1
                assert position.coverage_complete is False
                assert by_account[xaf_bank.id].reported_closing_balance == Decimal("110.00")
                assert by_account[xaf_bank.id].candidate_source_available is True
                assert by_account[usd_bank.id].status is StatementBalanceStatus.SOURCE_EVIDENCE_UNAVAILABLE
                assert by_account[usd_bank.id].candidate_source_available is False
                assert by_account[usd_bank.id].reported_closing_balance is None
                assert by_currency["XAF"].known_reported_balance_total == Decimal("110.00")
                assert by_currency["USD"].known_reported_balance_total is None
                assert by_currency["XAF"].coverage_complete is True
                assert by_currency["USD"].coverage_complete is False

                integrity_service = BankStatementImportService(session)
                retained_check = await integrity_service.verify_source_integrity(
                    organization.id,
                    actor.id,
                    statement_import.id,
                )
                assert retained_check["status"] is BankStatementSourceIntegrityStatus.VERIFIED
                assert retained_check["actual_content_hash"] == content_hash
                assert retained_check["actual_source_size_bytes"] == len(source_bytes)

                legacy_check = await integrity_service.verify_source_integrity(
                    organization.id,
                    actor.id,
                    legacy_import.id,
                )
                assert legacy_check["status"] is BankStatementSourceIntegrityStatus.SOURCE_UNAVAILABLE
                assert legacy_check["actual_content_hash"] is None
                assert legacy_check["actual_source_size_bytes"] is None

                integrity_audits = list(
                    (
                        await session.scalars(
                            select(AuditLog)
                            .where(
                                AuditLog.organization_id == organization.id,
                                AuditLog.action == "BANK_STATEMENT_SOURCE_INTEGRITY_CHECKED",
                            )
                            .order_by(AuditLog.sequence_no)
                        )
                    ).all()
                )
                assert len(integrity_audits) == 2
            finally:
                await session.close()
                if outer_transaction.is_active:
                    await outer_transaction.rollback()
    finally:
        await engine.dispose()
