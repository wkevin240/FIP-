import os
from datetime import date
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.dependencies import get_db
from app.core.enums.accounting import FiscalPeriodStatus, FiscalYearStatus
from app.core.enums.users import MembershipRole
from app.core.security import create_access_token
from app.main import create_application
from app.models.accounting.account import Account
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.fiscal_year import FiscalYear
from app.models.accounting.ledger_posting import LedgerPosting
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.audit.audit_log import AuditLog
from app.models.organization import Organization
from app.models.membership import OrganizationMembership
from app.models.user import User
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.services.accounting.fiscal_period_service import FiscalPeriodService


@pytest.mark.asyncio
async def test_journal_api_uses_migrated_postgres_contract() -> None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    database_uri = (
        f"postgresql+asyncpg://{os.getenv('POSTGRES_USER', 'fip_user')}"
        f":{os.getenv('POSTGRES_PASSWORD', 'fip_password')}@{server}"
        f":{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'fip_db')}"
    )
    engine = create_async_engine(database_uri, pool_pre_ping=True)

    organization_id = "api-contract-org"
    creator_id = "api-contract-creator"
    manager_id = "api-contract-manager"
    fiscal_year_id = "api-contract-year"
    fiscal_period_id = "api-contract-period"
    debit_id = "api-contract-debit"
    credit_id = "api-contract-credit"

    application = create_application()

    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )

        async def override_get_db():
            yield session

        # Keep API commits and rollbacks inside SAVEPOINTs while the outer
        # transaction remains available for complete teardown rollback.
        application.dependency_overrides[get_db] = override_get_db

        try:
            session.add_all(
                [
                    Organization(id=organization_id, name="api-contract-org"),
                    User(
                        id=creator_id,
                        email="api-contract-creator@example.invalid",
                        hashed_password="integration-only",
                        is_active=True,
                        is_superuser=False,
                    ),
                    User(
                        id=manager_id,
                        email="api-contract-manager@example.invalid",
                        hashed_password="integration-only",
                        is_active=True,
                        is_superuser=False,
                    ),
                    FiscalYear(
                        id=fiscal_year_id,
                        organization_id=organization_id,
                        name="API contract year",
                        start_date=date(2026, 1, 1),
                        end_date=date(2026, 12, 31),
                        status=FiscalYearStatus.OPEN,
                    ),
                    FiscalPeriod(
                        id=fiscal_period_id,
                        organization_id=organization_id,
                        fiscal_year_id=fiscal_year_id,
                        name="API contract period",
                        start_date=date(2026, 1, 1),
                        end_date=date(2026, 1, 31),
                        status=FiscalPeriodStatus.OPEN,
                    ),
                    Account(
                        id=debit_id,
                        organization_id=organization_id,
                        code="API-D",
                        name="Integration debit",
                        account_type="EXPENSE",
                        level=1,
                        path="/",
                    ),
                    Account(
                        id=credit_id,
                        organization_id=organization_id,
                        code="API-C",
                        name="Integration credit",
                        account_type="LIABILITY",
                        level=1,
                        path="/",
                    ),
                    OrganizationMembership(
                        user_id=creator_id,
                        organization_id=organization_id,
                        role=MembershipRole.ACCOUNTANT.value,
                        is_active=True,
                    ),
                    OrganizationMembership(
                        user_id=manager_id,
                        organization_id=organization_id,
                        role=MembershipRole.MANAGER.value,
                        is_active=True,
                    ),
                ]
            )
            await session.flush()

            creator_token = create_access_token(creator_id, organization_id)
            manager_token = create_access_token(manager_id, organization_id)
            payload = {
                "fiscal_period_id": fiscal_period_id,
                "entry_date": "2026-01-15",
                "description": "API contract integration proof",
                "idempotency_key": "api-contract-entry-1",
                "lines": [
                    {"account_id": debit_id, "debit": "100.00", "credit": "0.00"},
                    {"account_id": credit_id, "debit": "0.00", "credit": "100.00"},
                ],
            }

            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.post(
                    "/api/v1/accounting/journal-entries/",
                    json=payload,
                    headers={"Authorization": f"Bearer {creator_token}"},
                )
                assert response.status_code == 201, response.text
                created = response.json()
                assert created["organization_id"] == organization_id
                assert created["status"] == "DRAFT"
                assert created["created_by"] == creator_id
                assert created["posted_by"] is None
                lines_by_account = {line["account_id"]: line for line in created["lines"]}
                assert set(lines_by_account) == {debit_id, credit_id}
                assert Decimal(lines_by_account[debit_id]["debit"]) == Decimal("100.00")
                assert Decimal(lines_by_account[debit_id]["credit"]) == Decimal("0.00")
                assert Decimal(lines_by_account[credit_id]["debit"]) == Decimal("0.00")
                assert Decimal(lines_by_account[credit_id]["credit"]) == Decimal("100.00")

                entry_id = created["id"]
                read_response = await client.get(
                    f"/api/v1/accounting/journal-entries/{entry_id}",
                    headers={"Authorization": f"Bearer {creator_token}"},
                )
                assert read_response.status_code == 200, read_response.text
                assert read_response.json()["created_by"] == creator_id

                forbidden = await client.post(
                    f"/api/v1/accounting/journal-entries/{entry_id}/post",
                    headers={"Authorization": f"Bearer {creator_token}"},
                )
                assert forbidden.status_code == 403
                assert "creator cannot post" in forbidden.json()["detail"]

                postings = list(
                    await session.scalars(
                        select(LedgerPosting).where(LedgerPosting.journal_entry_id == entry_id)
                    )
                )
                assert postings == []

                manager_post = await client.post(
                    f"/api/v1/accounting/journal-entries/{entry_id}/post",
                    headers={"Authorization": f"Bearer {manager_token}"},
                )
                assert manager_post.status_code == 403
                assert manager_post.json()["detail"] == "Permission denied"
        finally:
            application.dependency_overrides.clear()
            await session.close()
            await transaction.rollback()
            await engine.dispose()


@pytest.mark.asyncio
async def test_journal_reversal_requires_approval_and_blocks_period_close_postgres() -> None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    database_uri = (
        f"postgresql+asyncpg://{os.getenv('POSTGRES_USER', 'fip_user')}"
        f":{os.getenv('POSTGRES_PASSWORD', 'fip_password')}@{server}"
        f":{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'fip_db')}"
    )
    engine = create_async_engine(database_uri, pool_pre_ping=True)
    suffix = uuid4().hex
    organization_id = f"reversal-approval-org-{suffix}"
    creator_id = f"reversal-approval-creator-{suffix}"
    owner_id = f"reversal-approval-owner-{suffix}"
    manager_id = f"reversal-approval-manager-{suffix}"
    fiscal_year_id = f"reversal-approval-year-{suffix}"
    fiscal_period_id = f"reversal-approval-period-{suffix}"
    debit_id = f"reversal-approval-debit-{suffix}"
    credit_id = f"reversal-approval-credit-{suffix}"
    application = create_application()

    async with engine.connect() as connection:
        outer_transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )

        async def override_get_db():
            yield session

        application.dependency_overrides[get_db] = override_get_db
        try:
            session.add_all(
                [
                    Organization(id=organization_id, name=f"Reversal approval {suffix}"),
                    User(
                        id=creator_id,
                        email=f"{creator_id}@example.invalid",
                        hashed_password="integration-only",
                        is_active=True,
                        is_superuser=False,
                    ),
                    User(
                        id=owner_id,
                        email=f"{owner_id}@example.invalid",
                        hashed_password="integration-only",
                        is_active=True,
                        is_superuser=False,
                    ),
                    User(
                        id=manager_id,
                        email=f"{manager_id}@example.invalid",
                        hashed_password="integration-only",
                        is_active=True,
                        is_superuser=False,
                    ),
                    OrganizationMembership(
                        user_id=creator_id,
                        organization_id=organization_id,
                        role=MembershipRole.ACCOUNTANT.value,
                        is_active=True,
                    ),
                    OrganizationMembership(
                        user_id=owner_id,
                        organization_id=organization_id,
                        role=MembershipRole.OWNER.value,
                        is_active=True,
                    ),
                    OrganizationMembership(
                        user_id=manager_id,
                        organization_id=organization_id,
                        role=MembershipRole.MANAGER.value,
                        is_active=True,
                    ),
                    FiscalYear(
                        id=fiscal_year_id,
                        organization_id=organization_id,
                        name="Reversal approval integration year",
                        start_date=date(2026, 1, 1),
                        end_date=date(2026, 12, 31),
                        status=FiscalYearStatus.OPEN,
                    ),
                    FiscalPeriod(
                        id=fiscal_period_id,
                        organization_id=organization_id,
                        fiscal_year_id=fiscal_year_id,
                        name="Reversal approval integration period",
                        start_date=date(2026, 1, 1),
                        end_date=date(2026, 1, 31),
                        status=FiscalPeriodStatus.OPEN,
                    ),
                    Account(
                        id=debit_id,
                        organization_id=organization_id,
                        code=f"RAD{suffix[:10].upper()}",
                        name="Reversal approval debit fixture",
                        account_type="EXPENSE",
                        level=1,
                        path="/",
                        is_active=True,
                    ),
                    Account(
                        id=credit_id,
                        organization_id=organization_id,
                        code=f"RAC{suffix[:10].upper()}",
                        name="Reversal approval credit fixture",
                        account_type="LIABILITY",
                        level=1,
                        path="/",
                        is_active=True,
                    ),
                ]
            )
            await session.flush()

            creator_headers = {
                "Authorization": f"Bearer {create_access_token(creator_id, organization_id)}"
            }
            owner_headers = {
                "Authorization": f"Bearer {create_access_token(owner_id, organization_id)}"
            }
            manager_headers = {
                "Authorization": f"Bearer {create_access_token(manager_id, organization_id)}"
            }
            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                async def create_and_post(label: str) -> str:
                    created = await client.post(
                        "/api/v1/accounting/journal-entries/",
                        headers=creator_headers,
                        json={
                            "fiscal_period_id": fiscal_period_id,
                            "entry_date": "2026-01-15",
                            "description": f"Disposable reversal source {label}",
                            "idempotency_key": f"reversal-source-{label}-{suffix}",
                            "lines": [
                                {"account_id": debit_id, "debit": "125.00", "credit": "0.00"},
                                {"account_id": credit_id, "debit": "0.00", "credit": "125.00"},
                            ],
                        },
                    )
                    assert created.status_code == 201, created.text
                    entry_id = created.json()["id"]
                    posted = await client.post(
                        f"/api/v1/accounting/journal-entries/{entry_id}/post",
                        headers=owner_headers,
                    )
                    assert posted.status_code == 200, posted.text
                    assert posted.json()["status"] == "POSTED"
                    return entry_id

                first_original_id = await create_and_post("first")
                second_original_id = await create_and_post("second")
                reversal_payload = {
                    "idempotency_key": f"shared-reversal-{suffix}",
                    "description": "Disposable controlled reversal",
                }
                decision_reason = "Independent approval of the requested reversal"

                manager_request_forbidden = await client.post(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reversal-requests",
                    headers=manager_headers,
                    json={"reason": "Managers decide but do not request"},
                )
                assert manager_request_forbidden.status_code == 403

                first_request = await client.post(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reversal-requests",
                    headers=owner_headers,
                    json={"reason": "Correct the first posted journal"},
                )
                assert first_request.status_code == 201, first_request.text
                first_request_id = first_request.json()["request_id"]

                request_retry = await client.post(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reversal-requests",
                    headers=owner_headers,
                    json={"reason": "Correct the first posted journal"},
                )
                assert request_retry.status_code == 201, request_retry.text
                assert request_retry.json()["id"] == first_request.json()["id"]

                first_decision_payload = {
                    "approve": True,
                    "reason": decision_reason,
                    "reversal": reversal_payload,
                }
                requester_decision_forbidden = await client.post(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reversal-requests/{first_request_id}/decision",
                    headers=owner_headers,
                    json=first_decision_payload,
                )
                assert requester_decision_forbidden.status_code == 403

                creator_decision_forbidden = await client.post(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reversal-requests/{first_request_id}/decision",
                    headers=creator_headers,
                    json=first_decision_payload,
                )
                assert creator_decision_forbidden.status_code == 403

                reverse_while_pending = await client.post(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reverse",
                    headers=owner_headers,
                    json={**reversal_payload, "request_id": first_request_id},
                )
                assert reverse_while_pending.status_code == 409

                first_decision = await client.post(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reversal-requests/{first_request_id}/decision",
                    headers=manager_headers,
                    json=first_decision_payload,
                )
                assert first_decision.status_code == 200, first_decision.text
                assert first_decision.json()["event"]["event_type"] == "REVERSAL_APPROVED"
                reversal_id = first_decision.json()["reversal"]["id"]
                assert first_decision.json()["reversal"]["reversal_of_id"] == first_original_id
                assert first_decision.json()["reversal"]["status"] == "POSTED"

                same_source_retry = await client.post(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reversal-requests/{first_request_id}/decision",
                    headers=manager_headers,
                    json=first_decision_payload,
                )
                assert same_source_retry.status_code == 200, same_source_retry.text
                assert same_source_retry.json()["reversal"]["id"] == reversal_id

                second_manager_request_forbidden = await client.post(
                    f"/api/v1/accounting/journal-entries/{second_original_id}/reversal-requests",
                    headers=manager_headers,
                    json={"reason": "Manager cannot initiate a reversal"},
                )
                assert second_manager_request_forbidden.status_code == 403

                different_source_request = await client.post(
                    f"/api/v1/accounting/journal-entries/{second_original_id}/reversal-requests",
                    headers=owner_headers,
                    json={"reason": "Correct the second posted journal"},
                )
                assert different_source_request.status_code == 201, different_source_request.text
                second_request_id = different_source_request.json()["request_id"]

                different_source_reuse = await client.post(
                    f"/api/v1/accounting/journal-entries/{second_original_id}/reversal-requests/{second_request_id}/decision",
                    headers=manager_headers,
                    json=first_decision_payload,
                )
                assert different_source_reuse.status_code == 409
                assert "different journal reversal" in different_source_reuse.json()["detail"]

                changed_retry = await client.post(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reversal-requests/{first_request_id}/decision",
                    headers=manager_headers,
                    json={
                        **first_decision_payload,
                        "reversal": {
                            **reversal_payload,
                            "description": "Changed reversal request",
                        },
                    },
                )
                assert changed_retry.status_code == 409

                lifecycle = await client.get(
                    f"/api/v1/accounting/journal-entries/{first_original_id}/reversal-lifecycle",
                    headers=owner_headers,
                )
                assert lifecycle.status_code == 200, lifecycle.text
                assert lifecycle.json()["lifecycle_status"] == "COMPLETED"
                assert lifecycle.json()["reversal_journal_entry_id"] == reversal_id

            first_original = await session.scalar(
                select(JournalEntry).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == first_original_id,
                )
            )
            second_original = await session.scalar(
                select(JournalEntry).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == second_original_id,
                )
            )
            reversal = await session.scalar(
                select(JournalEntry).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == reversal_id,
                )
            )
            assert first_original.status == JournalEntryStatus.REVERSED
            assert second_original.status == JournalEntryStatus.POSTED
            assert reversal.status == JournalEntryStatus.POSTED
            assert reversal.reversal_of_id == first_original_id

            assert await session.scalar(
                select(func.count(JournalEntry.id)).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.reversal_of_id == first_original_id,
                )
            ) == 1
            assert await session.scalar(
                select(func.count(JournalEntry.id)).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.reversal_of_id == second_original_id,
                )
            ) == 0
            assert await session.scalar(
                select(func.count(LedgerPosting.id)).where(
                    LedgerPosting.organization_id == organization_id,
                    LedgerPosting.journal_entry_id == reversal_id,
                )
            ) == 2

            readiness = await FiscalPeriodService(session).close_readiness(
                organization_id, fiscal_period_id
            )
            assert readiness["pending_journal_reversal_requests"] == 1
            assert readiness["ledger_reconciled"] is True
            assert readiness["ledger_balanced"] is True
            assert readiness["ready_to_close"] is False

            checklist = await FiscalPeriodService(session).close_checklist(
                organization_id, fiscal_period_id
            )
            pending_check = next(
                check for check in checklist["checks"]
                if check["code"] == "PENDING_JOURNAL_REVERSAL_REQUESTS"
            )
            assert pending_check["count"] == 1
            assert pending_check["blocks_close"] is True
            assert checklist["ledger_gate_passed"] is False

            with pytest.raises(HTTPException) as close_error:
                await FiscalPeriodService(session).close_period(
                    organization_id, fiscal_period_id, manager_id
                )
            assert close_error.value.status_code == 409
            assert "pending journal reversal" in close_error.value.detail.lower()

            assert await AuditLogRepository(session).verify_organization_chain(organization_id) is True
        finally:
            application.dependency_overrides.clear()
            await session.close()
            if outer_transaction.is_active:
                await outer_transaction.rollback()
            await engine.dispose()

