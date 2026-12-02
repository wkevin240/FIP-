import hashlib
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.accounting.account import Account
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.treasury.bank_statement_import import (
    BankStatementImport,
    BankStatementImportLine,
)
from app.models.treasury.bank_transaction import BankTransaction
from app.models.user import User
from app.schemas.treasury.bank_account import TreasuryBankAccountCreate
from app.schemas.treasury.statement_balance_position import StatementBalanceStatus
from app.services.treasury.bank_statement_import_service import BankStatementImportService
from app.services.treasury.statement_balance_position_service import (
    TreasuryStatementBalancePositionService,
)
from app.services.treasury.treasury_bank_account_service import TreasuryBankAccountService


def csv_v2(
    external_id: str,
    transaction_date: str,
    opening: str,
    amount: str,
    closing: str,
) -> bytes:
    return (
        "record_type,external_id,transaction_date,value_date,amount,running_balance,description,reference\n"
        f"OPENING_BALANCE,,,,{opening},,,\n"
        f"TRANSACTION,{external_id},{transaction_date},,{amount},{closing},Statement movement,\n"
        f"CLOSING_BALANCE,,,,{closing},,,\n"
    ).encode("utf-8")


def csv_v1(external_id: str, transaction_date: str) -> bytes:
    return (
        "external_id,transaction_date,value_date,amount,description,reference\n"
        f"{external_id},{transaction_date},,-1.00,Statement movement,\n"
    ).encode("utf-8")


async def create_context(
    session: AsyncSession,
    *,
    currency_code: str = "XAF",
) -> tuple[str, str, object]:
    suffix = uuid4().hex
    organization = Organization(name=f"Statement position organization {suffix}", is_active=True)
    actor = User(
        email=f"statement-position-{suffix}@example.invalid",
        full_name="Statement position test actor",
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
    ledger_account = Account(
        organization_id=organization.id,
        code=f"BANK-{suffix[:10].upper()}",
        name="Bank ledger account",
        is_active=True,
        account_type="ASSET",
        level=1,
        path="/BANK/",
    )
    session.add(ledger_account)
    await session.commit()

    bank_account = await TreasuryBankAccountService(session).create(
        organization.id,
        actor.id,
        TreasuryBankAccountCreate(
            ledger_account_id=ledger_account.id,
            bank_name="Test bank",
            account_name="Operating account",
            currency_code=currency_code,
        ),
    )
    return organization.id, actor.id, bank_account


async def add_bank_account(
    session: AsyncSession,
    organization_id: str,
    actor_id: str,
    *,
    currency_code: str,
    account_name: str,
) -> object:
    suffix = uuid4().hex
    ledger_account = Account(
        organization_id=organization_id,
        code=f"BANK-{suffix[:10].upper()}",
        name=f"{account_name} ledger account",
        is_active=True,
        account_type="ASSET",
        level=1,
        path="/BANK/",
    )
    session.add(ledger_account)
    await session.commit()
    return await TreasuryBankAccountService(session).create(
        organization_id,
        actor_id,
        TreasuryBankAccountCreate(
            ledger_account_id=ledger_account.id,
            bank_name="Test bank",
            account_name=account_name,
            currency_code=currency_code,
        ),
    )


async def import_statement(
    session: AsyncSession,
    organization_id: str,
    actor_id: str,
    bank_account_id: str,
    key: str,
    content: bytes,
) -> dict:
    return await BankStatementImportService(session).import_csv(
        organization_id,
        actor_id,
        bank_account_id,
        key,
        f"{key}.csv",
        content,
    )


@pytest.mark.asyncio
async def test_position_reports_available_balance_and_partial_currency_coverage(
    db_session: AsyncSession,
):
    organization_id, actor_id, first_account = await create_context(db_session)
    second_account = await add_bank_account(
        db_session,
        organization_id,
        actor_id,
        currency_code="XAF",
        account_name="Reserve account",
    )
    await import_statement(
        db_session,
        organization_id,
        actor_id,
        first_account.id,
        "position-xaf-v2",
        csv_v2("XAF-001", "2026-11-28", "1000.00", "125.00", "1125.00"),
    )

    position = await TreasuryStatementBalancePositionService(db_session).get_position(
        organization_id
    )
    by_account = {account.bank_account_id: account for account in position.accounts}
    xaf_total = next(item for item in position.currency_totals if item.currency_code == "XAF")

    assert position.active_bank_accounts == 2
    assert position.accounts_with_balance == 1
    assert position.coverage_complete is False
    assert by_account[first_account.id].status is StatementBalanceStatus.BALANCE_AVAILABLE
    assert by_account[first_account.id].reported_closing_balance == Decimal("1125.00")
    assert by_account[first_account.id].candidate_source_available is True
    assert by_account[first_account.id].last_transaction_date.isoformat() == "2026-11-28"
    assert by_account[second_account.id].status is StatementBalanceStatus.NO_IMPORTED_STATEMENT
    assert by_account[second_account.id].reported_closing_balance is None
    assert xaf_total.known_reported_balance_total == Decimal("1125.00")
    assert xaf_total.active_bank_accounts == 2
    assert xaf_total.accounts_with_balance == 1
    assert xaf_total.coverage_complete is False


@pytest.mark.asyncio
async def test_newer_csv_v1_prevents_reuse_of_an_older_csv_v2_balance(
    db_session: AsyncSession,
):
    organization_id, actor_id, bank_account = await create_context(db_session)
    await import_statement(
        db_session,
        organization_id,
        actor_id,
        bank_account.id,
        "older-balanced-statement",
        csv_v2("OLD-001", "2026-11-28", "1000.00", "125.00", "1125.00"),
    )
    await import_statement(
        db_session,
        organization_id,
        actor_id,
        bank_account.id,
        "newer-unbalanced-statement",
        csv_v1("NEW-001", "2026-11-29"),
    )

    position = await TreasuryStatementBalancePositionService(db_session).get_position(
        organization_id
    )
    account = position.accounts[0]
    total = position.currency_totals[0]

    assert account.status is StatementBalanceStatus.BALANCE_NOT_PROVIDED
    assert account.candidate_format_version == "CSV_V1"
    assert account.last_transaction_date.isoformat() == "2026-11-29"
    assert account.reported_closing_balance is None
    assert total.known_reported_balance_total is None
    assert total.coverage_complete is False


@pytest.mark.asyncio
async def test_identical_reimport_does_not_make_latest_statement_ambiguous(
    db_session: AsyncSession,
):
    organization_id, actor_id, bank_account = await create_context(db_session)
    content = csv_v2("DUP-001", "2026-11-30", "100.00", "10.00", "110.00")
    await import_statement(
        db_session, organization_id, actor_id, bank_account.id, "same-file-first", content
    )
    await import_statement(
        db_session, organization_id, actor_id, bank_account.id, "same-file-retry", content
    )

    position = await TreasuryStatementBalancePositionService(db_session).get_position(
        organization_id
    )
    account = position.accounts[0]

    assert account.status is StatementBalanceStatus.BALANCE_AVAILABLE
    assert account.candidate_content_count == 1
    assert account.reported_closing_balance == Decimal("110.00")


@pytest.mark.asyncio
async def test_different_latest_statements_with_same_last_date_are_ambiguous(
    db_session: AsyncSession,
):
    organization_id, actor_id, bank_account = await create_context(db_session)
    await import_statement(
        db_session,
        organization_id,
        actor_id,
        bank_account.id,
        "same-date-first",
        csv_v2("AMB-001", "2026-11-30", "100.00", "10.00", "110.00"),
    )
    await import_statement(
        db_session,
        organization_id,
        actor_id,
        bank_account.id,
        "same-date-second",
        csv_v2("AMB-002", "2026-11-30", "200.00", "20.00", "220.00"),
    )

    position = await TreasuryStatementBalancePositionService(db_session).get_position(
        organization_id
    )
    account = position.accounts[0]
    total = position.currency_totals[0]

    assert account.status is StatementBalanceStatus.AMBIGUOUS_LATEST_STATEMENT
    assert account.candidate_content_count == 2
    assert account.reported_closing_balance is None
    assert total.known_reported_balance_total is None
    assert total.accounts_with_balance == 0


@pytest.mark.asyncio
async def test_position_is_scoped_to_the_requested_organization(db_session: AsyncSession):
    first_org, first_actor, first_account = await create_context(db_session)
    second_org, second_actor, second_account = await create_context(db_session)
    await import_statement(
        db_session,
        second_org,
        second_actor,
        second_account.id,
        "other-tenant-statement",
        csv_v2("OTHER-001", "2026-11-30", "50.00", "5.00", "55.00"),
    )

    position = await TreasuryStatementBalancePositionService(db_session).get_position(
        first_org
    )

    assert position.organization_id == first_org
    assert [account.bank_account_id for account in position.accounts] == [first_account.id]
    assert position.active_bank_accounts == 1
    assert position.accounts_with_balance == 0


@pytest.mark.asyncio
async def test_csv_v2_balance_is_not_published_without_retained_source_evidence(
    db_session: AsyncSession,
):
    organization_id, actor_id, bank_account = await create_context(db_session)
    source_bytes = (
        b"record_type,external_id,transaction_date,value_date,amount,running_balance,description,reference\n"
        b"OPENING_BALANCE,,,,100.00,,,\n"
        b"TRANSACTION,LEGACY-001,2026-11-30,,10.00,110.00,Statement movement,\n"
        b"CLOSING_BALANCE,,,,110.00,,,\n"
    )
    statement_import = BankStatementImport(
        organization_id=organization_id,
        treasury_bank_account_id=bank_account.id,
        imported_by_user_id=actor_id,
        idempotency_key="legacy-import-without-retained-source",
        content_hash=hashlib.sha256(source_bytes).hexdigest(),
        source_filename="legacy.csv",
        source_content=None,
        source_size_bytes=None,
        format_version="CSV_V2",
        opening_balance=Decimal("100.00"),
        closing_balance=Decimal("110.00"),
        row_count=1,
        imported_count=1,
        duplicate_count=0,
        status="COMPLETED",
    )
    db_session.add(statement_import)
    await db_session.flush()

    transaction = BankTransaction(
        organization_id=organization_id,
        treasury_bank_account_id=bank_account.id,
        source_import_id=statement_import.id,
        transaction_date=date(2026, 11, 30),
        value_date=None,
        amount=Decimal("10.00"),
        running_balance=Decimal("110.00"),
        description="Legacy statement movement",
        reference=None,
        external_id="LEGACY-001",
        row_hash=hashlib.sha256(b"legacy-row").hexdigest(),
    )
    db_session.add(transaction)
    await db_session.flush()
    db_session.add(
        BankStatementImportLine(
            organization_id=organization_id,
            statement_import_id=statement_import.id,
            line_number=3,
            external_id=transaction.external_id,
            bank_transaction_id=transaction.id,
            row_hash=transaction.row_hash,
            status="IMPORTED",
        )
    )
    await db_session.flush()

    position = await TreasuryStatementBalancePositionService(db_session).get_position(
        organization_id
    )
    account = position.accounts[0]

    assert account.candidate_import_id == statement_import.id
    assert account.candidate_source_available is False
    assert account.source_content_hash == hashlib.sha256(source_bytes).hexdigest()
    assert account.status is StatementBalanceStatus.SOURCE_EVIDENCE_UNAVAILABLE
    assert account.reported_closing_balance is None
    assert position.accounts_with_balance == 0
