import os
from datetime import date
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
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
from app.models.audit.audit_log import AuditLog
from app.models.customer import Customer
from app.models.customer_invoice_journal_entry import CustomerInvoiceJournalEntry
from app.models.customer_invoice_journal_entry_void_event import CustomerInvoiceJournalEntryVoidEvent
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.user import User
from app.repositories.audit.audit_log_repository import AuditLogRepository


@pytest.mark.asyncio
async def test_customer_invoice_journal_void_rejection_approval_and_replacement_through_api():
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
    organization_id = f"ar-void-org-{suffix}"
    actor_ids = {
        "invoice_creator": f"ar-void-invoice-creator-{suffix}",
        "invoice_issuer": f"ar-void-invoice-issuer-{suffix}",
        "journal_creator_v1": f"ar-void-journal-creator-v1-{suffix}",
        "void_requester": f"ar-void-requester-{suffix}",
        "void_decider": f"ar-void-decider-{suffix}",
        "journal_creator_v2": f"ar-void-journal-creator-v2-{suffix}",
        "poster": f"ar-void-poster-{suffix}",
    }
    customer_id = f"ar-void-customer-{suffix}"
    fiscal_year_id = f"ar-void-year-{suffix}"
    fiscal_period_id = f"ar-void-period-{suffix}"
    receivable_id = f"ar-void-receivable-{suffix}"
    revenue_id = f"ar-void-revenue-{suffix}"
    tax_id = f"ar-void-tax-{suffix}"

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
            organization = Organization(
                id=organization_id,
                name=f"AR void integration {suffix}",
                functional_currency_code="XAF",
            )
            users = [
                User(
                    id=user_id,
                    email=f"{user_id}@example.invalid",
                    full_name=key.replace("_", " ").title(),
                    hashed_password="integration-only",
                    is_active=True,
                    is_superuser=False,
                )
                for key, user_id in actor_ids.items()
            ]
            role_by_user = {
                actor_ids["void_requester"]: MembershipRole.OWNER.value,
                actor_ids["void_decider"]: MembershipRole.MANAGER.value,
            }
            memberships = [
                OrganizationMembership(
                    user_id=user.id,
                    organization_id=organization_id,
                    role=role_by_user.get(user.id, MembershipRole.ACCOUNTANT.value),
                    is_active=True,
                )
                for user in users
            ]
            customer = Customer(
                id=customer_id,
                organization_id=organization_id,
                code=f"ARVOID{suffix[:10].upper()}",
                legal_name="Disposable customer-invoice void fixture",
                is_active=True,
                created_by=actor_ids["invoice_creator"],
                updated_by=actor_ids["invoice_creator"],
            )
            fiscal_year = FiscalYear(
                id=fiscal_year_id,
                organization_id=organization_id,
                name="2026",
                start_date=date(2026, 1, 1),
                end_date=date(2026, 12, 31),
                status=FiscalYearStatus.OPEN,
            )
            fiscal_period = FiscalPeriod(
                id=fiscal_period_id,
                organization_id=organization_id,
                fiscal_year_id=fiscal_year_id,
                name="January 2026",
                start_date=date(2026, 1, 1),
                end_date=date(2026, 1, 31),
                status=FiscalPeriodStatus.OPEN,
            )
            accounts = [
                Account(
                    id=receivable_id,
                    organization_id=organization_id,
                    code=f"ARV{suffix[:10].upper()}",
                    name="Explicit receivable fixture account",
                    account_type="ASSET",
                    level=1,
                    path="/",
                    is_active=True,
                ),
                Account(
                    id=revenue_id,
                    organization_id=organization_id,
                    code=f"RVV{suffix[:10].upper()}",
                    name="Explicit revenue fixture account",
                    account_type="REVENUE",
                    level=1,
                    path="/",
                    is_active=True,
                ),
                Account(
                    id=tax_id,
                    organization_id=organization_id,
                    code=f"TXV{suffix[:10].upper()}",
                    name="Explicit tax-component fixture account",
                    account_type="LIABILITY",
                    level=1,
                    path="/",
                    is_active=True,
                ),
            ]
            session.add_all([organization, *users, *memberships, customer, fiscal_year, fiscal_period, *accounts])
            await session.flush()

            tokens = {key: create_access_token(user_id, organization_id) for key, user_id in actor_ids.items()}
            headers = {key: {"Authorization": f"Bearer {token}"} for key, token in tokens.items()}
            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                async def issue_invoice(invoice_number: str) -> str:
                    created = await client.post(
                        "/api/v1/customer-invoices/",
                        headers=headers["invoice_creator"],
                        json={
                            "customer_id": customer_id,
                            "invoice_number": invoice_number,
                            "invoice_date": "2026-01-15",
                            "due_date": "2026-01-31",
                            "currency_code": "XAF",
                            "subtotal": "100.00",
                            "tax_amount": "19.25",
                            "total_amount": "119.25",
                        },
                    )
                    assert created.status_code == 201, created.text
                    invoice_id = created.json()["id"]
                    issued = await client.post(
                        f"/api/v1/customer-invoices/{invoice_id}/issue",
                        headers=headers["invoice_issuer"],
                    )
                    assert issued.status_code == 200, issued.text
                    return invoice_id

                async def create_journal(invoice_id: str, actor_key: str):
                    response = await client.post(
                        f"/api/v1/customer-invoices/{invoice_id}/accounting-entry",
                        headers=headers[actor_key],
                        json={
                            "fiscal_period_id": fiscal_period_id,
                            "receivable_account_id": receivable_id,
                            "revenue_account_id": revenue_id,
                            "tax_account_id": tax_id,
                        },
                    )
                    assert response.status_code == 201, response.text
                    return response.json()

                async def request_void(invoice_id: str, journal_id: str):
                    return await client.post(
                        f"/api/v1/customer-invoices/{invoice_id}/accounting-entry/{journal_id}/void-request",
                        headers=headers["void_requester"],
                        json={"reason": "Correction required before posting"},
                    )

                async def decide_void(invoice_id: str, journal_id: str, approve: bool):
                    return await client.post(
                        f"/api/v1/customer-invoices/{invoice_id}/accounting-entry/{journal_id}/void-decision",
                        headers=headers["void_decider"],
                        json={"approve": approve, "reason": "Independent review of the correction request"},
                    )

                rejected_invoice_id = await issue_invoice(f"AR-VOID-REJECT-{suffix[:10].upper()}")
                rejected_draft = await create_journal(rejected_invoice_id, "journal_creator_v1")
                rejected_journal_id = rejected_draft["id"]
                self_void = await client.post(
                    f"/api/v1/customer-invoices/{rejected_invoice_id}/accounting-entry/{rejected_journal_id}/void-request",
                    headers=headers["journal_creator_v1"],
                    json={"reason": "Creator cannot request own void"},
                )
                assert self_void.status_code == 403
                rejected_request = await request_void(rejected_invoice_id, rejected_journal_id)
                assert rejected_request.status_code == 201, rejected_request.text
                self_decision = await client.post(
                    f"/api/v1/customer-invoices/{rejected_invoice_id}/accounting-entry/{rejected_journal_id}/void-decision",
                    headers=headers["void_requester"],
                    json={"approve": False, "reason": "Requester cannot decide own request"},
                )
                assert self_decision.status_code == 403
                rejected_decision = await decide_void(rejected_invoice_id, rejected_journal_id, False)
                assert rejected_decision.status_code == 200, rejected_decision.text
                assert rejected_decision.json()["event_type"] == "VOID_REJECTED"
                rejected_post = await client.post(
                    f"/api/v1/accounting/journal-entries/{rejected_journal_id}/post",
                    headers=headers["poster"],
                )
                assert rejected_post.status_code == 200, rejected_post.text
                rejected_lifecycle = await client.get(
                    f"/api/v1/customer-invoices/{rejected_invoice_id}/accounting-entry/{rejected_journal_id}/void-lifecycle",
                    headers=headers["poster"],
                )
                assert rejected_lifecycle.status_code == 200
                assert rejected_lifecycle.json()["lifecycle_status"] == "ACTIVE"
                assert [event["event_type"] for event in rejected_lifecycle.json()["events"]] == ["VOID_REQUESTED", "VOID_REJECTED"]

                approved_invoice_id = await issue_invoice(f"AR-VOID-APPROVE-{suffix[:10].upper()}")
                original_draft = await create_journal(approved_invoice_id, "journal_creator_v1")
                original_journal_id = original_draft["id"]
                pending_request = await request_void(approved_invoice_id, original_journal_id)
                assert pending_request.status_code == 201, pending_request.text
                pending_post = await client.post(
                    f"/api/v1/accounting/journal-entries/{original_journal_id}/post",
                    headers=headers["poster"],
                )
                assert pending_post.status_code == 409
                approved_decision = await decide_void(approved_invoice_id, original_journal_id, True)
                assert approved_decision.status_code == 200, approved_decision.text
                assert approved_decision.json()["event_type"] == "VOID_APPROVED"
                approved_post = await client.post(
                    f"/api/v1/accounting/journal-entries/{original_journal_id}/post",
                    headers=headers["poster"],
                )
                assert approved_post.status_code == 409

                replacement_draft = await create_journal(approved_invoice_id, "journal_creator_v2")
                replacement_journal_id = replacement_draft["id"]
                assert replacement_journal_id != original_journal_id
                assert replacement_draft["status"] == "DRAFT"
                latest = await client.get(
                    f"/api/v1/customer-invoices/{approved_invoice_id}/accounting-entry",
                    headers=headers["poster"],
                )
                assert latest.status_code == 200
                assert latest.json()["id"] == replacement_journal_id
                replacement_lifecycle = await client.get(
                    f"/api/v1/customer-invoices/{approved_invoice_id}/accounting-entry/{original_journal_id}/void-lifecycle",
                    headers=headers["poster"],
                )
                assert replacement_lifecycle.status_code == 200
                assert replacement_lifecycle.json()["lifecycle_status"] == "VOIDED"
                assert replacement_lifecycle.json()["version_number"] == 1
                assert [event["event_type"] for event in replacement_lifecycle.json()["events"]] == ["VOID_REQUESTED", "VOID_APPROVED"]
                replacement_post = await client.post(
                    f"/api/v1/accounting/journal-entries/{replacement_journal_id}/post",
                    headers=headers["poster"],
                )
                assert replacement_post.status_code == 200, replacement_post.text

            links = list(
                await session.scalars(
                    select(CustomerInvoiceJournalEntry)
                    .where(
                        CustomerInvoiceJournalEntry.organization_id == organization_id,
                        CustomerInvoiceJournalEntry.invoice_id == approved_invoice_id,
                    )
                    .order_by(CustomerInvoiceJournalEntry.version_number.asc())
                )
            )
            assert [link.version_number for link in links] == [1, 2]
            assert [link.journal_entry_id for link in links] == [original_journal_id, replacement_journal_id]

            old_postings = await session.scalar(
                select(func.count(LedgerPosting.id)).where(
                    LedgerPosting.organization_id == organization_id,
                    LedgerPosting.journal_entry_id == original_journal_id,
                )
            )
            new_postings = await session.scalar(
                select(func.count(LedgerPosting.id)).where(
                    LedgerPosting.organization_id == organization_id,
                    LedgerPosting.journal_entry_id == replacement_journal_id,
                )
            )
            rejected_postings = await session.scalar(
                select(func.count(LedgerPosting.id)).where(
                    LedgerPosting.organization_id == organization_id,
                    LedgerPosting.journal_entry_id == rejected_journal_id,
                )
            )
            assert old_postings == 0
            assert new_postings == 3
            assert rejected_postings == 3

            events = list(
                await session.scalars(
                    select(CustomerInvoiceJournalEntryVoidEvent)
                    .where(CustomerInvoiceJournalEntryVoidEvent.organization_id == organization_id)
                    .order_by(
                        CustomerInvoiceJournalEntryVoidEvent.source_link_id,
                        CustomerInvoiceJournalEntryVoidEvent.sequence_number,
                    )
                )
            )
            assert len(events) == 4
            with pytest.raises(DBAPIError) as immutable_event:
                async with session.begin_nested():
                    await session.execute(
                        text(
                            """
                            UPDATE customer_invoice_journal_entry_void_events
                               SET reason = 'tampered'
                             WHERE organization_id = :organization_id AND id = :event_id
                            """
                        ),
                        {"organization_id": organization_id, "event_id": events[-1].id},
                    )
            assert getattr(immutable_event.value.orig, "sqlstate", None) == "55000"
            assert await AuditLogRepository(session).verify_organization_chain(organization_id) is True
            posting_audit_count = await session.scalar(
                select(func.count(AuditLog.id)).where(
                    AuditLog.organization_id == organization_id,
                    AuditLog.action == "JOURNAL_ENTRY_POSTED",
                )
            )
            assert posting_audit_count == 2
        finally:
            application.dependency_overrides.clear()
            await session.close()
            if outer_transaction.is_active:
                await outer_transaction.rollback()
            await engine.dispose()
