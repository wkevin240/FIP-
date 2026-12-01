import os
from datetime import date
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select, text, update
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
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.user import User
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.services.accounting.fiscal_period_service import FiscalPeriodService


@pytest.mark.asyncio
async def test_customer_invoice_journal_provenance_runs_through_authenticated_api_and_posting():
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
    organization_id = f"ar-provenance-org-{suffix}"
    invoice_creator_id = f"ar-provenance-invoice-creator-{suffix}"
    invoice_issuer_id = f"ar-provenance-invoice-issuer-{suffix}"
    journal_creator_id = f"ar-provenance-journal-creator-{suffix}"
    journal_poster_id = f"ar-provenance-journal-poster-{suffix}"
    customer_id = f"ar-provenance-customer-{suffix}"
    fiscal_year_id = f"ar-provenance-year-{suffix}"
    fiscal_period_id = f"ar-provenance-period-{suffix}"
    receivable_id = f"ar-provenance-receivable-{suffix}"
    revenue_id = f"ar-provenance-revenue-{suffix}"
    revenue_alt_id = f"ar-provenance-revenue-alt-{suffix}"
    tax_id = f"ar-provenance-tax-{suffix}"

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
                name=f"AR provenance integration {suffix}",
                functional_currency_code="XAF",
            )
            users = [
                User(
                    id=user_id,
                    email=f"{user_id}@example.invalid",
                    full_name=label,
                    hashed_password="integration-only",
                    is_active=True,
                    is_superuser=False,
                )
                for user_id, label in (
                    (invoice_creator_id, "Invoice creator fixture"),
                    (invoice_issuer_id, "Invoice issuer fixture"),
                    (journal_creator_id, "Accounting journal creator fixture"),
                    (journal_poster_id, "Accounting journal poster fixture"),
                )
            ]
            memberships = [
                OrganizationMembership(
                    user_id=user.id,
                    organization_id=organization_id,
                    role=MembershipRole.ACCOUNTANT.value,
                    is_active=True,
                )
                for user in users
            ]
            customer = Customer(
                id=customer_id,
                organization_id=organization_id,
                code=f"AR{suffix[:12].upper()}",
                legal_name="Disposable customer-invoice provenance fixture",
                is_active=True,
                created_by=invoice_creator_id,
                updated_by=invoice_creator_id,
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
                    code=f"AR{suffix[:10].upper()}",
                    name="Explicit receivable fixture account",
                    account_type="ASSET",
                    level=1,
                    path="/",
                    is_active=True,
                ),
                Account(
                    id=revenue_id,
                    organization_id=organization_id,
                    code=f"RV{suffix[:10].upper()}",
                    name="Explicit revenue fixture account",
                    account_type="REVENUE",
                    level=1,
                    path="/",
                    is_active=True,
                ),
                Account(
                    id=revenue_alt_id,
                    organization_id=organization_id,
                    code=f"R2{suffix[:10].upper()}",
                    name="Alternate explicit revenue fixture account",
                    account_type="REVENUE",
                    level=1,
                    path="/",
                    is_active=True,
                ),
                Account(
                    id=tax_id,
                    organization_id=organization_id,
                    code=f"TX{suffix[:10].upper()}",
                    name="Explicit tax-component fixture account",
                    account_type="LIABILITY",
                    level=1,
                    path="/",
                    is_active=True,
                ),
            ]
            session.add_all([organization, *users, *memberships, customer, fiscal_year, fiscal_period, *accounts])
            await session.flush()

            tokens = {
                user_id: create_access_token(user_id, organization_id)
                for user_id in (
                    invoice_creator_id,
                    invoice_issuer_id,
                    journal_creator_id,
                    journal_poster_id,
                )
            }
            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                invoice_response = await client.post(
                    "/api/v1/customer-invoices/",
                    headers={"Authorization": f"Bearer {tokens[invoice_creator_id]}"},
                    json={
                        "customer_id": customer_id,
                        "invoice_number": f"AR-PROV-{suffix[:10].upper()}",
                        "invoice_date": "2026-01-15",
                        "due_date": "2026-01-31",
                        "currency_code": "XAF",
                        "subtotal": "100.00",
                        "tax_amount": "19.25",
                        "total_amount": "119.25",
                    },
                )
                assert invoice_response.status_code == 201, invoice_response.text
                invoice = invoice_response.json()
                invoice_id = invoice["id"]

                issue_response = await client.post(
                    f"/api/v1/customer-invoices/{invoice_id}/issue",
                    headers={"Authorization": f"Bearer {tokens[invoice_issuer_id]}"},
                )
                assert issue_response.status_code == 200, issue_response.text
                assert issue_response.json()["status"] == "ISSUED"

                mapping = {
                    "fiscal_period_id": fiscal_period_id,
                    "receivable_account_id": receivable_id,
                    "revenue_account_id": revenue_id,
                    "tax_account_id": tax_id,
                }
                for forbidden_actor_id in (invoice_creator_id, invoice_issuer_id):
                    forbidden_response = await client.post(
                        f"/api/v1/customer-invoices/{invoice_id}/accounting-entry",
                        headers={"Authorization": f"Bearer {tokens[forbidden_actor_id]}"},
                        json=mapping,
                    )
                    assert forbidden_response.status_code == 403
                draft_response = await client.post(
                    f"/api/v1/customer-invoices/{invoice_id}/accounting-entry",
                    headers={"Authorization": f"Bearer {tokens[journal_creator_id]}"},
                    json=mapping,
                )
                assert draft_response.status_code == 201, draft_response.text
                draft = draft_response.json()
                assert draft["status"] == "DRAFT"
                assert draft["created_by"] == journal_creator_id
                journal_entry_id = draft["id"]

                source_link = await session.scalar(
                    select(CustomerInvoiceJournalEntry).where(
                        CustomerInvoiceJournalEntry.organization_id == organization_id,
                        CustomerInvoiceJournalEntry.invoice_id == invoice_id,
                    )
                )
                assert source_link is not None
                assert source_link.journal_entry_id == journal_entry_id
                assert source_link.created_by == journal_creator_id
                assert len(source_link.request_hash) == 64

                read_response = await client.get(
                    f"/api/v1/customer-invoices/{invoice_id}/accounting-entry",
                    headers={"Authorization": f"Bearer {tokens[journal_poster_id]}"},
                )
                assert read_response.status_code == 200, read_response.text
                assert read_response.json()["id"] == journal_entry_id

                repeated_response = await client.post(
                    f"/api/v1/customer-invoices/{invoice_id}/accounting-entry",
                    headers={"Authorization": f"Bearer {tokens[journal_creator_id]}"},
                    json=mapping,
                )
                assert repeated_response.status_code == 201, repeated_response.text
                assert repeated_response.json()["id"] == journal_entry_id
                link_count = await session.scalar(
                    select(func.count(CustomerInvoiceJournalEntry.id)).where(
                        CustomerInvoiceJournalEntry.organization_id == organization_id,
                        CustomerInvoiceJournalEntry.invoice_id == invoice_id,
                    )
                )
                assert link_count == 1

                conflicting_mapping = {**mapping, "revenue_account_id": revenue_alt_id}
                conflict_response = await client.post(
                    f"/api/v1/customer-invoices/{invoice_id}/accounting-entry",
                    headers={"Authorization": f"Bearer {tokens[journal_creator_id]}"},
                    json=conflicting_mapping,
                )
                assert conflict_response.status_code == 409

                await session.execute(
                    update(Account).where(Account.id == receivable_id).values(is_active=False)
                )
                await session.commit()
                inactive_account_post = await client.post(
                    f"/api/v1/accounting/journal-entries/{journal_entry_id}/post",
                    headers={"Authorization": f"Bearer {tokens[journal_poster_id]}"},
                )
                assert inactive_account_post.status_code == 409
                postings_while_account_inactive = await session.scalar(
                    select(func.count(LedgerPosting.id)).where(
                        LedgerPosting.organization_id == organization_id,
                        LedgerPosting.journal_entry_id == journal_entry_id,
                    )
                )
                assert postings_while_account_inactive == 0
                await session.execute(
                    update(Account).where(Account.id == receivable_id).values(is_active=True)
                )
                await session.commit()

                post_response = await client.post(
                    f"/api/v1/accounting/journal-entries/{journal_entry_id}/post",
                    headers={"Authorization": f"Bearer {tokens[journal_poster_id]}"},
                )
                assert post_response.status_code == 200, post_response.text
                assert post_response.json()["status"] == "POSTED"
                assert post_response.json()["posted_by"] == journal_poster_id

                repeated_post = await client.post(
                    f"/api/v1/accounting/journal-entries/{journal_entry_id}/post",
                    headers={"Authorization": f"Bearer {tokens[journal_poster_id]}"},
                )
                assert repeated_post.status_code == 200, repeated_post.text
                assert repeated_post.json()["id"] == journal_entry_id

            postings = list(
                await session.scalars(
                    select(LedgerPosting).where(
                        LedgerPosting.organization_id == organization_id,
                        LedgerPosting.journal_entry_id == journal_entry_id,
                    )
                )
            )
            assert len(postings) == 3
            assert sum((Decimal(row.debit) for row in postings), Decimal("0.00")) == Decimal("119.25")
            assert sum((Decimal(row.credit) for row in postings), Decimal("0.00")) == Decimal("119.25")

            posting_audit_count = await session.scalar(
                select(func.count(AuditLog.id)).where(
                    AuditLog.organization_id == organization_id,
                    AuditLog.entity_type == "journal_entry",
                    AuditLog.entity_id == journal_entry_id,
                    AuditLog.action == "JOURNAL_ENTRY_POSTED",
                )
            )
            assert posting_audit_count == 1
            assert await AuditLogRepository(session).verify_organization_chain(organization_id) is True

            checklist = await FiscalPeriodService(session).close_checklist(
                organization_id,
                fiscal_period_id,
            )
            checks = {item["code"]: item for item in checklist["checks"]}
            assert checks["ISSUED_CUSTOMER_INVOICES_WITHOUT_POSTED_JOURNAL"]["count"] == 0
            assert checks["ISSUED_CUSTOMER_INVOICES_POSTED_OUTSIDE_PERIOD"]["count"] == 0

            with pytest.raises(DBAPIError) as link_immutable:
                async with session.begin_nested():
                    await session.execute(
                        text(
                            """
                            UPDATE customer_invoice_journal_entries
                               SET request_hash = :hash
                             WHERE organization_id = :organization_id
                               AND invoice_id = :invoice_id
                            """
                        ),
                        {
                            "hash": "d" * 64,
                            "organization_id": organization_id,
                            "invoice_id": invoice_id,
                        },
                    )
            assert getattr(link_immutable.value.orig, "sqlstate", None) == "55000"

            with pytest.raises(DBAPIError) as journal_immutable:
                async with session.begin_nested():
                    await session.execute(
                        text(
                            """
                            UPDATE journal_entries
                               SET description = 'tampered linked journal'
                             WHERE organization_id = :organization_id AND id = :journal_id
                            """
                        ),
                        {"organization_id": organization_id, "journal_id": journal_entry_id},
                    )
            assert getattr(journal_immutable.value.orig, "sqlstate", None) == "55000"

            with pytest.raises(DBAPIError) as line_immutable:
                async with session.begin_nested():
                    await session.execute(
                        text(
                            """
                            UPDATE journal_entry_lines
                               SET debit = 99.00
                             WHERE journal_entry_id = :journal_id AND line_number = 1
                            """
                        ),
                        {"journal_id": journal_entry_id},
                    )
            assert getattr(line_immutable.value.orig, "sqlstate", None) == "55000"

            with pytest.raises(DBAPIError) as invoice_immutable:
                async with session.begin_nested():
                    await session.execute(
                        text(
                            """
                            UPDATE customer_invoices
                               SET total_amount = 120.00
                             WHERE organization_id = :organization_id AND id = :invoice_id
                            """
                        ),
                        {"organization_id": organization_id, "invoice_id": invoice_id},
                    )
            assert getattr(invoice_immutable.value.orig, "sqlstate", None) == "55000"

            bad_transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=bad_transport, base_url="http://test") as client:
                bad_invoice_response = await client.post(
                    "/api/v1/customer-invoices/",
                    headers={"Authorization": f"Bearer {tokens[invoice_creator_id]}"},
                    json={
                        "customer_id": customer_id,
                        "invoice_number": f"AR-BAD-{suffix[:10].upper()}",
                        "invoice_date": "2026-01-16",
                        "due_date": "2026-01-31",
                        "currency_code": "XAF",
                        "subtotal": "100.00",
                        "tax_amount": "19.25",
                        "total_amount": "119.25",
                    },
                )
                assert bad_invoice_response.status_code == 201, bad_invoice_response.text
                bad_invoice = bad_invoice_response.json()
                bad_issue_response = await client.post(
                    f"/api/v1/customer-invoices/{bad_invoice['id']}/issue",
                    headers={"Authorization": f"Bearer {tokens[invoice_issuer_id]}"},
                )
                assert bad_issue_response.status_code == 200, bad_issue_response.text

            bad_journal_id = f"bad-ar-journal-{suffix}"
            bad_key = f"customer-invoice:{bad_invoice['id']}:recognition:v1"
            bad_hash = "a" * 64
            await session.execute(
                text(
                    """
                    INSERT INTO journal_entries (
                        id, organization_id, fiscal_period_id, entry_date, reference,
                        description, status, idempotency_key, idempotency_hash,
                        created_by, created_at, updated_at
                    ) VALUES (
                        :id, :organization_id, :period_id, DATE '2026-01-16',
                        :reference, 'invalid source journal fixture', 'DRAFT',
                        :idempotency_key, :idempotency_hash, :created_by, now(), now()
                    )
                    """
                ),
                {
                    "id": bad_journal_id,
                    "organization_id": organization_id,
                    "period_id": fiscal_period_id,
                    "reference": bad_invoice["invoice_number"],
                    "idempotency_key": bad_key,
                    "idempotency_hash": bad_hash,
                    "created_by": journal_creator_id,
                },
            )
            await session.execute(
                text(
                    """
                    INSERT INTO journal_entry_lines (
                        id, journal_entry_id, line_number, account_id,
                        description, debit, credit, created_at, updated_at
                    ) VALUES
                        (:line1, :journal_id, 1, :receivable, 'receivable', 119.24, 0, now(), now()),
                        (:line2, :journal_id, 2, :revenue, 'revenue', 0, 100.00, now(), now()),
                        (:line3, :journal_id, 3, :tax, 'tax', 0, 19.25, now(), now())
                    """
                ),
                {
                    "line1": f"{bad_journal_id}-1",
                    "line2": f"{bad_journal_id}-2",
                    "line3": f"{bad_journal_id}-3",
                    "journal_id": bad_journal_id,
                    "receivable": receivable_id,
                    "revenue": revenue_id,
                    "tax": tax_id,
                },
            )
            with pytest.raises(DBAPIError) as mismatched_source:
                async with session.begin_nested():
                    await session.execute(
                        text(
                            """
                            INSERT INTO customer_invoice_journal_entries (
                                id, created_at, updated_at, organization_id, invoice_id,
                                journal_entry_id, receivable_account_id, revenue_account_id,
                                tax_account_id, idempotency_key, request_hash, created_by
                            ) VALUES (
                                :id, now(), now(), :organization_id, :invoice_id,
                                :journal_id, :receivable, :revenue, :tax,
                                :idempotency_key, :request_hash, :created_by
                            )
                            """
                        ),
                        {
                            "id": f"bad-ar-link-{suffix}",
                            "organization_id": organization_id,
                            "invoice_id": bad_invoice["id"],
                            "journal_id": bad_journal_id,
                            "receivable": receivable_id,
                            "revenue": revenue_id,
                            "tax": tax_id,
                            "idempotency_key": bad_key,
                            "request_hash": bad_hash,
                            "created_by": journal_creator_id,
                        },
                    )
            assert getattr(mismatched_source.value.orig, "sqlstate", None) == "23514"
            assert "receivable line" in str(mismatched_source.value).lower()
        finally:
            application.dependency_overrides.clear()
            await session.close()
            if outer_transaction.is_active:
                await outer_transaction.rollback()
            await engine.dispose()
