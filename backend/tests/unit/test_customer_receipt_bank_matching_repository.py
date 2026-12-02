import hashlib
from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.accounting.account import Account
from app.models.customer import Customer
from app.models.customer_receipt import CustomerReceipt
from app.models.organization import Organization
from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_statement_import import (
    BankStatementImport,
    BankStatementImportLine,
)
from app.models.treasury.bank_transaction import BankTransaction
from app.models.user import User
from app.services.treasury.customer_receipt_matching_service import (
    CustomerReceiptBankMatchingService,
)


async def create_context(session: AsyncSession, suffix: str):
    organization = Organization(name=f"Matching organization {suffix}", is_active=True)
    actor = User(
        email=f"matching-{suffix}@example.invalid",
        full_name="Matching integration actor",
        hashed_password="not-a-real-password-hash",
        is_active=True,
        is_superuser=False,
    )
    session.add_all([organization, actor])
    await session.flush()

    ledger_account = Account(
        organization_id=organization.id,
        code=f"BK-{suffix}",
        name="Bank ledger account",
        is_active=True,
        account_type="ASSET",
        level=1,
        path="/BANK/",
    )
    customer = Customer(
        organization_id=organization.id,
        code=f"C-{suffix}",
        legal_name="Matching integration customer",
        is_active=True,
        created_by=actor.id,
        updated_by=actor.id,
    )
    session.add_all([ledger_account, customer])
    await session.flush()

    bank_account = TreasuryBankAccount(
        organization_id=organization.id,
        ledger_account_id=ledger_account.id,
        bank_name="Integration bank",
        account_name="Operating account",
        currency_code="XAF",
        is_active=True,
        created_by=actor.id,
    )
    session.add(bank_account)
    await session.flush()

    statement_import = BankStatementImport(
        organization_id=organization.id,
        treasury_bank_account_id=bank_account.id,
        imported_by_user_id=actor.id,
        idempotency_key=f"matching-import-{suffix}",
        content_hash=hashlib.sha256(b"source").hexdigest(),
        source_filename="statement.csv",
        source_content=b"source",
        source_size_bytes=6,
        format_version="CSV_V1",
        row_count=1,
        imported_count=1,
        duplicate_count=0,
        status="COMPLETED",
    )
    session.add(statement_import)
    await session.flush()

    transaction = BankTransaction(
        organization_id=organization.id,
        treasury_bank_account_id=bank_account.id,
        source_import_id=statement_import.id,
        transaction_date=date(2026, 11, 28),
        value_date=None,
        amount=Decimal("100.00"),
        description="Customer collection",
        reference="RCPT-REF",
        external_id=f"BANK-{suffix}",
        row_hash="b" * 64,
    )
    session.add(transaction)
    await session.flush()
    session.add(
        BankStatementImportLine(
            id=f"line-{suffix}",
            organization_id=organization.id,
            statement_import_id=statement_import.id,
            line_number=2,
            external_id=transaction.external_id,
            bank_transaction_id=transaction.id,
            row_hash=transaction.row_hash,
            status="IMPORTED",
        )
    )
    await session.flush()

    return organization, actor, customer, bank_account, statement_import, transaction


@pytest.mark.asyncio
async def test_repository_uses_tenant_currency_amount_date_and_exact_reference(
    db_session: AsyncSession,
):
    organization, actor, customer, bank_account, _, transaction = await create_context(
        db_session, "primary"
    )
    exact_receipt = CustomerReceipt(
        organization_id=organization.id,
        customer_id=customer.id,
        receipt_number="RCPT-EXACT",
        receipt_date=date(2026, 11, 28),
        currency_code="XAF",
        amount=Decimal("100.00"),
        created_by=actor.id,
    )
    reference_conflict = CustomerReceipt(
        organization_id=organization.id,
        customer_id=customer.id,
        receipt_number="RCPT-REF",
        receipt_date=date(2026, 11, 27),
        currency_code="USD",
        amount=Decimal("90.00"),
        created_by=actor.id,
    )
    db_session.add_all([exact_receipt, reference_conflict])

    other_org, other_actor, other_customer, _, _, _ = await create_context(db_session, "other")
    foreign_receipt = CustomerReceipt(
        organization_id=other_org.id,
        customer_id=other_customer.id,
        receipt_number="FOREIGN-RECEIPT",
        receipt_date=date(2026, 11, 28),
        currency_code="XAF",
        amount=Decimal("100.00"),
        created_by=other_actor.id,
    )
    db_session.add(foreign_receipt)
    await db_session.flush()

    result = await CustomerReceiptBankMatchingService(db_session).preview(
        organization.id,
        bank_account.id,
        transaction.id,
    )

    candidate_ids = {candidate.receipt_id for candidate in result.candidates}
    assert result.status == "AMBIGUOUS"
    assert candidate_ids == {exact_receipt.id, reference_conflict.id}
    assert foreign_receipt.id not in candidate_ids
    by_id = {candidate.receipt_id: candidate for candidate in result.candidates}
    assert by_id[exact_receipt.id].match_basis == "AMOUNT_DATE"
    assert by_id[exact_receipt.id].currency_match is True
    assert by_id[reference_conflict.id].match_basis == "REFERENCE_ONLY"
    assert by_id[reference_conflict.id].currency_match is False
    assert result.source_available is True
    assert result.source_sha256_verified is True
    assert result.source_line_available is True
    assert result.source_line_number == 2
    assert result.automatic_match_created is False

    receipt_count = await db_session.scalar(
        select(CustomerReceipt.id).where(
            CustomerReceipt.organization_id == organization.id,
            CustomerReceipt.id == exact_receipt.id,
        )
    )
    assert receipt_count == exact_receipt.id


@pytest.mark.asyncio
async def test_competing_bank_transaction_prevents_unique_candidate_status(db_session: AsyncSession):
    organization, actor, customer, bank_account, statement_import, transaction = await create_context(
        db_session, "competing"
    )
    receipt = CustomerReceipt(
        organization_id=organization.id,
        customer_id=customer.id,
        receipt_number="RCPT-COMPETING",
        receipt_date=date(2026, 11, 28),
        currency_code="XAF",
        amount=Decimal("100.00"),
        created_by=actor.id,
    )
    competing_transaction = BankTransaction(
        organization_id=organization.id,
        treasury_bank_account_id=bank_account.id,
        source_import_id=statement_import.id,
        transaction_date=date(2026, 11, 28),
        value_date=None,
        amount=Decimal("100.00"),
        description="Second collection with same amount and date",
        reference="OTHER-REFERENCE",
        external_id="BANK-COMPETING-2",
        row_hash="c" * 64,
    )
    db_session.add_all([receipt, competing_transaction])
    await db_session.flush()

    result = await CustomerReceiptBankMatchingService(db_session).preview(
        organization.id,
        bank_account.id,
        transaction.id,
    )

    assert result.status == "AMBIGUOUS"
    assert result.competing_bank_transaction_count == 1
    assert "COMPETING_BANK_MOVEMENTS" in result.blockers


@pytest.mark.asyncio
async def test_bank_account_lookup_does_not_cross_tenant_boundary(db_session: AsyncSession):
    _, _, _, bank_account, _, transaction = await create_context(db_session, "tenant")
    other_organization = Organization(name="Unrelated matching organization", is_active=True)
    db_session.add(other_organization)
    await db_session.flush()

    with pytest.raises(HTTPException) as error:
        await CustomerReceiptBankMatchingService(db_session).preview(
            other_organization.id,
            bank_account.id,
            transaction.id,
        )

    assert error.value.status_code == 404
