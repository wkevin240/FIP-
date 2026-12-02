import hashlib
import json
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.accounting.account import Account
from app.models.audit.audit_log import AuditLog
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_statement_import import BankStatementImport, BankStatementImportLine
from app.models.treasury.bank_transaction import BankTransaction
from app.models.user import User
from app.schemas.treasury.bank_account import TreasuryBankAccountCreate
from app.schemas.treasury.bank_statement_import import BankStatementSourceIntegrityStatus
from app.services.treasury.bank_statement_import_service import BankStatementImportService
from app.services.treasury.treasury_bank_account_service import TreasuryBankAccountService

CSV = (
    "external_id,transaction_date,value_date,amount,description,reference\n"
    "BANK-001,2026-11-28,2026-11-29,125.50,Customer collection,REF-1\n"
    "BANK-002,2026-11-28,,-25.00,Bank fee,\n"
)


async def create_treasury_context(session: AsyncSession, *, active: bool = True) -> tuple[str, str]:
    organization = Organization(name="Bank import test organization", is_active=True)
    actor = User(
        email="bank-import-test@example.invalid",
        full_name="Bank import test actor",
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
        code="BANK-TEST",
        name="Bank ledger account",
        is_active=active,
        account_type="ASSET",
        level=1,
        path="/BANK-TEST/",
    )
    session.add(ledger_account)
    await session.commit()
    return organization.id, actor.id


async def create_bank_profile(
    session: AsyncSession,
    organization_id: str,
    actor_id: str,
) -> TreasuryBankAccount:
    return await TreasuryBankAccountService(session).create(
        organization_id,
        actor_id,
        TreasuryBankAccountCreate(
            ledger_account_id=(
                await session.scalar(
                    select(Account.id).where(Account.organization_id == organization_id)
                )
            ),
            bank_name="Test bank",
            account_name="Operating account",
            currency_code="xaf",
        ),
    )


@pytest.mark.asyncio
async def test_import_is_idempotent_and_retains_duplicate_source_lines(db_session: AsyncSession):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    service = BankStatementImportService(db_session)

    first = await service.import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "statement-key-1",
        "../../november.csv",
        CSV.encode("utf-8"),
    )
    retry = await service.import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "statement-key-1",
        "november.csv",
        CSV.encode("utf-8"),
    )

    assert first["id"] == retry["id"]
    assert first["source_filename"] == "november.csv"
    assert first["row_count"] == 2
    assert first["imported_count"] == 2
    assert first["duplicate_count"] == 0
    assert [line.status for line in first["lines"]] == ["IMPORTED", "IMPORTED"]

    duplicate_batch = await service.import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "statement-key-2",
        "november-copy.csv",
        CSV.encode("utf-8"),
    )
    assert duplicate_batch["imported_count"] == 0
    assert duplicate_batch["duplicate_count"] == 2
    assert [line.status for line in duplicate_batch["lines"]] == ["DUPLICATE", "DUPLICATE"]

    transaction_count = await db_session.scalar(
        select(func.count(BankTransaction.id)).where(
            BankTransaction.organization_id == organization_id
        )
    )
    import_count = await db_session.scalar(
        select(func.count(BankStatementImport.id)).where(
            BankStatementImport.organization_id == organization_id
        )
    )
    line_count = await db_session.scalar(
        select(func.count(BankStatementImportLine.id)).where(
            BankStatementImportLine.organization_id == organization_id
        )
    )
    audit_count = await db_session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.organization_id == organization_id,
            AuditLog.action == "BANK_STATEMENT_IMPORTED",
        )
    )

    assert transaction_count == 2
    assert import_count == 2
    assert line_count == 4
    assert audit_count == 2


@pytest.mark.asyncio
async def test_import_rejects_reused_keys_and_external_ids_with_changed_content(db_session: AsyncSession):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    service = BankStatementImportService(db_session)

    await service.import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "statement-key",
        "statement.csv",
        CSV.encode("utf-8"),
    )

    with pytest.raises(HTTPException) as key_conflict:
        await service.import_csv(
            organization_id,
            actor_id,
            bank_account.id,
            "statement-key",
            "statement.csv",
            CSV.replace("125.50", "126.50").encode("utf-8"),
        )
    assert key_conflict.value.status_code == 409

    changed_external_source = (
        "external_id,transaction_date,value_date,amount,description,reference\n"
        "BANK-001,2026-11-28,2026-11-29,126.50,Customer collection,REF-1\n"
    )
    with pytest.raises(HTTPException) as external_conflict:
        await service.import_csv(
            organization_id,
            actor_id,
            bank_account.id,
            "different-idempotency-key",
            "changed.csv",
            changed_external_source.encode("utf-8"),
        )
    assert external_conflict.value.status_code == 409

    import_count = await db_session.scalar(
        select(func.count(BankStatementImport.id)).where(
            BankStatementImport.organization_id == organization_id
        )
    )
    transaction_count = await db_session.scalar(
        select(func.count(BankTransaction.id)).where(
            BankTransaction.organization_id == organization_id
        )
    )
    assert import_count == 1
    assert transaction_count == 2


@pytest.mark.asyncio
async def test_bank_profile_rejects_inactive_ledger_account(db_session: AsyncSession):
    organization_id, actor_id = await create_treasury_context(db_session, active=False)
    ledger_account_id = await db_session.scalar(
        select(Account.id).where(Account.organization_id == organization_id)
    )

    with pytest.raises(HTTPException) as error:
        await TreasuryBankAccountService(db_session).create(
            organization_id,
            actor_id,
            TreasuryBankAccountCreate(
                ledger_account_id=ledger_account_id,
                account_name="Inactive account",
                currency_code="XAF",
            ),
        )

    assert error.value.status_code == 409
    profile_count = await db_session.scalar(
        select(func.count(TreasuryBankAccount.id)).where(
            TreasuryBankAccount.organization_id == organization_id
        )
    )
    assert profile_count == 0



@pytest.mark.asyncio
async def test_original_source_is_returned_byte_for_byte_and_access_is_audited(
    db_session: AsyncSession,
):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    service = BankStatementImportService(db_session)
    original = CSV.encode("utf-8")

    imported = await service.import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "source-evidence-key",
        "november-statement.csv",
        original,
    )

    assert imported["source_available"] is True
    assert imported["source_size_bytes"] == len(original)

    filename, returned, content_hash = await service.get_source(
        organization_id,
        actor_id,
        imported["id"],
    )

    assert filename == "november-statement.csv"
    assert returned == original
    assert content_hash == imported["content_hash"]

    access_count = await db_session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.organization_id == organization_id,
            AuditLog.action == "BANK_STATEMENT_SOURCE_ACCESSED",
        )
    )
    assert access_count == 1



@pytest.mark.asyncio
async def test_source_retrieval_rejects_hash_mismatch_without_audit_access(
    db_session: AsyncSession,
):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    service = BankStatementImportService(db_session)
    imported = await service.import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "source-integrity-key",
        "statement.csv",
        CSV.encode("utf-8"),
    )

    stored_import = await service.repository.get_import_with_source(
        organization_id,
        imported["id"],
    )
    assert stored_import is not None
    stored_import.source_content = b"tampered source"

    with pytest.raises(HTTPException) as error:
        await service.get_source(organization_id, actor_id, imported["id"])

    assert error.value.status_code == 500
    access_count = await db_session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.organization_id == organization_id,
            AuditLog.action == "BANK_STATEMENT_SOURCE_ACCESSED",
        )
    )
    assert access_count == 0


@pytest.mark.asyncio
async def test_source_integrity_check_verifies_hash_and_size_without_returning_bytes(
    db_session: AsyncSession,
):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    original = CSV.encode("utf-8")
    imported = await BankStatementImportService(db_session).import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "source-integrity-verified",
        "statement.csv",
        original,
    )

    result = await BankStatementImportService(db_session).verify_source_integrity(
        organization_id,
        actor_id,
        imported["id"],
    )

    assert result["status"] is BankStatementSourceIntegrityStatus.VERIFIED
    assert result["source_available"] is True
    assert result["expected_content_hash"] == imported["content_hash"]
    assert result["actual_content_hash"] == imported["content_hash"]
    assert result["expected_source_size_bytes"] == len(original)
    assert result["actual_source_size_bytes"] == len(original)
    assert "source_content" not in result

    audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.organization_id == organization_id,
            AuditLog.action == "BANK_STATEMENT_SOURCE_INTEGRITY_CHECKED",
        )
    )
    assert audit is not None
    assert json.loads(audit.payload_json)["status"] == "VERIFIED"


@pytest.mark.asyncio
async def test_source_integrity_check_reports_legacy_source_unavailable(
    db_session: AsyncSession,
):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    imported = await BankStatementImportService(db_session).import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "source-integrity-unavailable",
        "statement.csv",
        CSV.encode("utf-8"),
    )
    service = BankStatementImportService(db_session)
    stored = await service.repository.get_import_with_source(
        organization_id,
        imported["id"],
    )
    assert stored is not None
    stored.source_content = None
    stored.source_size_bytes = None

    result = await service.verify_source_integrity(
        organization_id,
        actor_id,
        imported["id"],
    )

    assert result["status"] is BankStatementSourceIntegrityStatus.SOURCE_UNAVAILABLE
    assert result["source_available"] is False
    assert result["actual_content_hash"] is None
    assert result["actual_source_size_bytes"] is None
    audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.organization_id == organization_id,
            AuditLog.action == "BANK_STATEMENT_SOURCE_INTEGRITY_CHECKED",
        )
    )
    assert audit is not None
    assert json.loads(audit.payload_json)["status"] == "SOURCE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_source_integrity_check_reports_hash_mismatch_and_audits_failure(
    db_session: AsyncSession,
):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    imported = await BankStatementImportService(db_session).import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "source-integrity-mismatch",
        "statement.csv",
        CSV.encode("utf-8"),
    )
    service = BankStatementImportService(db_session)
    stored = await service.repository.get_import_with_source(
        organization_id,
        imported["id"],
    )
    assert stored is not None
    stored.source_content = b"tampered source"

    result = await service.verify_source_integrity(
        organization_id,
        actor_id,
        imported["id"],
    )

    assert result["status"] is BankStatementSourceIntegrityStatus.INTEGRITY_MISMATCH
    assert result["source_available"] is True
    assert result["actual_content_hash"] != result["expected_content_hash"]
    assert result["actual_source_size_bytes"] == len(b"tampered source")
    audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.organization_id == organization_id,
            AuditLog.action == "BANK_STATEMENT_SOURCE_INTEGRITY_CHECKED",
        )
    )
    assert audit is not None
    assert json.loads(audit.payload_json)["status"] == "INTEGRITY_MISMATCH"


@pytest.mark.asyncio
async def test_source_download_rejects_size_mismatch_even_when_hash_matches(
    db_session: AsyncSession,
):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    imported = await BankStatementImportService(db_session).import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "source-integrity-size-mismatch",
        "statement.csv",
        CSV.encode("utf-8"),
    )
    service = BankStatementImportService(db_session)
    stored = await service.repository.get_import_with_source(
        organization_id,
        imported["id"],
    )
    assert stored is not None
    tampered = b"replacement"
    stored.source_content = tampered
    stored.content_hash = hashlib.sha256(tampered).hexdigest()

    with pytest.raises(HTTPException) as error:
        await service.get_source(organization_id, actor_id, imported["id"])

    assert error.value.status_code == 500


CSV_V2 = (
    "record_type,external_id,transaction_date,value_date,amount,running_balance,description,reference\n"
    "OPENING_BALANCE,,,,100.00,,,\n"
    "TRANSACTION,BANK-V2-001,2026-11-28,,25.50,125.50,Customer collection,REF-V2-1\n"
    "TRANSACTION,BANK-V2-002,2026-11-28,,-5.50,120.00,Bank fee,\n"
    "CLOSING_BALANCE,,,,120.00,,,\n"
)


@pytest.mark.asyncio
async def test_csv_v2_persists_source_balances_and_running_balance_chain(db_session: AsyncSession):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    service = BankStatementImportService(db_session)

    imported = await service.import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "statement-v2-key",
        "november-v2.csv",
        CSV_V2.encode("utf-8"),
    )

    assert imported["format_version"] == "CSV_V2"
    assert imported["opening_balance"] == Decimal("100.00")
    assert imported["closing_balance"] == Decimal("120.00")
    assert imported["row_count"] == 2
    assert [line.line_number for line in imported["lines"]] == [3, 4]

    transactions = list(
        (
            await db_session.scalars(
                select(BankTransaction)
                .where(BankTransaction.organization_id == organization_id)
                .order_by(BankTransaction.external_id)
            )
        ).all()
    )
    assert [transaction.running_balance for transaction in transactions] == [
        Decimal("125.50"),
        Decimal("120.00"),
    ]


@pytest.mark.asyncio
async def test_csv_v2_rejects_running_balance_gap_without_partial_import(db_session: AsyncSession):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    service = BankStatementImportService(db_session)
    invalid = CSV_V2.replace(
        "25.50,125.50,Customer collection",
        "25.50,124.50,Customer collection",
    )

    with pytest.raises(HTTPException) as error:
        await service.import_csv(
            organization_id,
            actor_id,
            bank_account.id,
            "statement-v2-gap-key",
            "invalid-v2.csv",
            invalid.encode("utf-8"),
        )

    assert error.value.status_code == 422
    assert await db_session.scalar(
        select(func.count(BankStatementImport.id)).where(
            BankStatementImport.organization_id == organization_id
        )
    ) == 0
    assert await db_session.scalar(
        select(func.count(BankTransaction.id)).where(
            BankTransaction.organization_id == organization_id
        )
    ) == 0


@pytest.mark.asyncio
async def test_csv_v2_rejects_closing_balance_mismatch(db_session: AsyncSession):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    invalid = CSV_V2.replace(
        "CLOSING_BALANCE,,,,120.00",
        "CLOSING_BALANCE,,,,121.00",
    )

    with pytest.raises(HTTPException) as error:
        await BankStatementImportService(db_session).import_csv(
            organization_id,
            actor_id,
            bank_account.id,
            "statement-v2-closing-key",
            "invalid-closing-v2.csv",
            invalid.encode("utf-8"),
        )

    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_csv_v2_running_balance_is_part_of_duplicate_identity(db_session: AsyncSession):
    organization_id, actor_id = await create_treasury_context(db_session)
    bank_account = await create_bank_profile(db_session, organization_id, actor_id)
    service = BankStatementImportService(db_session)
    first = (
        "record_type,external_id,transaction_date,value_date,amount,running_balance,description,reference\n"
        "OPENING_BALANCE,,,,100.00,,,\n"
        "TRANSACTION,BANK-V2-DUP,2026-11-28,,10.00,110.00,Collection,REF-DUP\n"
        "CLOSING_BALANCE,,,,110.00,,,\n"
    )
    second = first.replace("100.00", "200.00").replace("110.00", "210.00")

    await service.import_csv(
        organization_id,
        actor_id,
        bank_account.id,
        "statement-v2-duplicate-first",
        "first-v2.csv",
        first.encode("utf-8"),
    )
    with pytest.raises(HTTPException) as error:
        await service.import_csv(
            organization_id,
            actor_id,
            bank_account.id,
            "statement-v2-duplicate-second",
            "second-v2.csv",
            second.encode("utf-8"),
        )

    assert error.value.status_code == 409
