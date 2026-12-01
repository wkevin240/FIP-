"""PostgreSQL contract for persisted period-close snapshots and independent sign-off."""

import os
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.schemas.accounting.fiscal_period import FiscalPeriodReopen
from app.schemas.invoicing.customer_receipt import CustomerReceiptCreate
from app.schemas.supplier_invoice import SupplierInvoiceCreate, SupplierInvoiceUpdate
from app.schemas.supplier_payment import (
    SupplierPaymentAllocationCreate,
    SupplierPaymentCreate,
    SupplierPaymentReverse,
)
from app.models.supplier_payment import SupplierPaymentMethod
from app.services.invoicing.customer_invoice_service import CustomerInvoiceService
from app.services.invoicing.customer_receipt_service import CustomerReceiptService
from app.services.supplier_invoice_service import SupplierInvoiceService
from app.services.supplier_payment_service import SupplierPaymentService
from app.services.treasury.bank_statement_import_service import BankStatementImportService
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.schemas.accounting.fiscal_period_close_run import (
    FiscalPeriodCloseRunCreate,
    FiscalPeriodCloseRunDecision,
)
from app.services.accounting.fiscal_period_close_run_service import (
    FiscalPeriodCloseRunService,
)
from app.services.accounting.fiscal_period_service import FiscalPeriodService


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


async def create_tenant(session: AsyncSession) -> dict[str, str]:
    suffix = uuid4().hex
    organization_id = f"close-run-org-{suffix}"
    creator_id = f"close-run-accountant-{suffix}"
    reviewer_id = f"close-run-manager-{suffix}"
    owner_id = f"close-run-owner-{suffix}"
    fiscal_year_id = f"close-run-year-{suffix}"
    period_id = f"close-run-period-{suffix}"

    await session.execute(
        text(
            """
            INSERT INTO organizations (id, name, is_active, functional_currency_code)
            VALUES (:id, :name, TRUE, 'XAF')
            """
        ),
        {"id": organization_id, "name": organization_id},
    )
    for user_id, role in (
        (creator_id, "ACCOUNTANT"),
        (reviewer_id, "MANAGER"),
        (owner_id, "OWNER"),
    ):
        await session.execute(
            text(
                """
                INSERT INTO users (
                    id, email, full_name, hashed_password, is_active, is_superuser
                ) VALUES (
                    :id, :email, :full_name, 'technical-fixture-only', TRUE, FALSE
                )
                """
            ),
            {
                "id": user_id,
                "email": f"{user_id}@example.invalid",
                "full_name": role,
            },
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
                "id": f"membership-{user_id}",
                "user_id": user_id,
                "organization_id": organization_id,
                "role": role,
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
                :id, :organization_id, :fiscal_year_id, 'December',
                DATE '2026-12-01', DATE '2026-12-31', 'OPEN'
            )
            """
        ),
        {
            "id": period_id,
            "organization_id": organization_id,
            "fiscal_year_id": fiscal_year_id,
        },
    )
    return {
        "organization_id": organization_id,
        "creator_id": creator_id,
        "reviewer_id": reviewer_id,
        "owner_id": owner_id,
        "fiscal_year_id": fiscal_year_id,
        "period_id": period_id,
    }


async def close_period_with_approved_run(
    session: AsyncSession,
    tenant: dict[str, str],
    reason: str,
) -> None:
    close_service = FiscalPeriodCloseRunService(session)
    run = await close_service.create(
        tenant["organization_id"],
        tenant["period_id"],
        tenant["creator_id"],
        FiscalPeriodCloseRunCreate(request_id=uuid4()),
    )
    approved = await close_service.decide(
        tenant["organization_id"],
        tenant["period_id"],
        run.id,
        tenant["reviewer_id"],
        FiscalPeriodCloseRunDecision(
            request_id=uuid4(),
            approve=True,
            reason=reason,
            acknowledge_review_items=True,
        ),
    )
    assert approved.status == "APPROVED"
    closed = await FiscalPeriodService(session).close_period(
        tenant["organization_id"], tenant["period_id"], tenant["owner_id"]
    )
    assert closed.status.value == "CLOSED"
    await session.commit()


@pytest.mark.asyncio
async def test_close_run_is_idempotent_maker_checker_and_database_immutable():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        service = FiscalPeriodCloseRunService(session)
        create_request = FiscalPeriodCloseRunCreate(request_id=uuid4())

        run = await service.create(
            tenant["organization_id"], tenant["period_id"],
            tenant["creator_id"], create_request,
        )
        assert run.status == "PENDING"
        assert run.snapshot.ledger_gate_passed is True
        assert run.snapshot.review_required is False
        assert [event.event_type for event in run.events] == ["CREATED"]

        retried = await service.create(
            tenant["organization_id"], tenant["period_id"],
            tenant["creator_id"], create_request,
        )
        assert retried.id == run.id
        assert len(retried.events) == 1

        with pytest.raises(HTTPException) as reused_by_other_actor:
            await service.create(
                tenant["organization_id"], tenant["period_id"],
                tenant["reviewer_id"], create_request,
            )
        assert reused_by_other_actor.value.status_code == 409

        decision = FiscalPeriodCloseRunDecision(
            request_id=uuid4(),
            approve=True,
            reason="Independent review of the captured close checklist",
        )
        with pytest.raises(HTTPException) as self_approval:
            await service.decide(
                tenant["organization_id"], tenant["period_id"],
                run.id, tenant["creator_id"], decision,
            )
        assert self_approval.value.status_code == 403

        approved = await service.decide(
            tenant["organization_id"], tenant["period_id"],
            run.id, tenant["reviewer_id"], decision,
        )
        assert approved.status == "APPROVED"
        assert [event.event_type for event in approved.events] == ["CREATED", "APPROVED"]

        retried_decision = await service.decide(
            tenant["organization_id"], tenant["period_id"],
            run.id, tenant["reviewer_id"], decision,
        )
        assert retried_decision.status == "APPROVED"
        assert len(retried_decision.events) == 2

        closed = await FiscalPeriodService(session).close_period(
            tenant["organization_id"], tenant["period_id"], tenant["owner_id"]
        )
        assert closed.status.value == "CLOSED"
        retried_close = await FiscalPeriodService(session).close_period(
            tenant["organization_id"], tenant["period_id"], tenant["owner_id"]
        )
        assert retried_close.status.value == "CLOSED"
        closed_run = await service.get(
            tenant["organization_id"], tenant["period_id"], run.id
        )
        assert closed_run.status == "CLOSED"
        assert closed_run.is_current is True
        assert closed_run.current_snapshot_sha256 == run.snapshot_sha256
        assert [event.event_type for event in closed_run.events] == [
            "CREATED", "APPROVED", "CLOSED"
        ]
        assert closed_run.events[-1].actor_id == tenant["owner_id"]


        await FiscalPeriodService(session).reopen_period(
            tenant["organization_id"],
            tenant["period_id"],
            tenant["owner_id"],
            FiscalPeriodReopen(reason="Controlled reopen to verify a new close cycle"),
        )
        second_run = await service.create(
            tenant["organization_id"],
            tenant["period_id"],
            tenant["creator_id"],
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )
        second_approved = await service.decide(
            tenant["organization_id"],
            tenant["period_id"],
            second_run.id,
            tenant["reviewer_id"],
            FiscalPeriodCloseRunDecision(
                request_id=uuid4(),
                approve=True,
                reason="Independent approval for the second close cycle",
            ),
        )
        assert second_approved.status == "APPROVED"
        second_closed = await FiscalPeriodService(session).close_period(
            tenant["organization_id"], tenant["period_id"], tenant["owner_id"]
        )
        assert second_closed.status.value == "CLOSED"

        historical_run = await service.get(
            tenant["organization_id"], tenant["period_id"], run.id
        )
        current_run = await service.get(
            tenant["organization_id"], tenant["period_id"], second_run.id
        )
        assert historical_run.status == "CLOSED"
        assert historical_run.is_current is False
        assert current_run.status == "CLOSED"
        assert current_run.is_current is True
        sequences = (
            await session.execute(
                text(
                    """
                    SELECT sequence_number
                      FROM fiscal_period_close_runs
                     WHERE organization_id = :org AND fiscal_period_id = :period
                     ORDER BY sequence_number
                    """
                ),
                {"org": tenant["organization_id"], "period": tenant["period_id"]},
            )
        ).scalars().all()
        assert sequences == [1, 2]
        assert await AuditLogRepository(session).verify_organization_chain(
            tenant["organization_id"]
        )

        async def assert_immutable(statement: str, params: dict[str, str] | None = None):
            with pytest.raises(DBAPIError) as error:
                async with session.begin_nested():
                    await session.execute(text(statement), params or {})
            sqlstate = getattr(error.value.orig, "sqlstate", None)
            assert sqlstate == "55000"

        await assert_immutable(
            "UPDATE fiscal_period_close_runs SET snapshot_json = '{}' WHERE id = :id",
            {"id": run.id},
        )
        await assert_immutable(
            "DELETE FROM fiscal_period_close_runs WHERE id = :id",
            {"id": run.id},
        )
        await assert_immutable("TRUNCATE fiscal_period_close_run_events")
        await assert_immutable(
            "UPDATE fiscal_period_close_run_events SET reason = 'tampered' WHERE close_run_id = :id",
            {"id": run.id},
        )
        await assert_immutable(
            "DELETE FROM fiscal_period_close_run_events WHERE close_run_id = :id",
            {"id": run.id},
        )
        await assert_immutable("TRUNCATE fiscal_period_close_runs CASCADE")


@pytest.mark.asyncio
async def test_period_status_cannot_be_closed_by_direct_sql_without_close_event():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)

        with pytest.raises(DBAPIError) as blocked:
            async with session.begin_nested():
                await session.execute(
                    text(
                        "UPDATE fiscal_periods SET status = 'CLOSED' "
                        "WHERE organization_id = :org AND id = :period"
                    ),
                    {
                        "org": tenant["organization_id"],
                        "period": tenant["period_id"],
                    },
                )
        assert getattr(blocked.value.orig, "sqlstate", None) == "23514"

        with pytest.raises(DBAPIError) as closed_insert:
            async with session.begin_nested():
                await session.execute(
                    text(
                        """
                        INSERT INTO fiscal_periods (
                            id, organization_id, fiscal_year_id, name,
                            start_date, end_date, status, created_at, updated_at
                        ) VALUES (
                            :id, :org, :year, 'Direct closed insert',
                            DATE '2026-01-01', DATE '2026-01-31', 'CLOSED', NOW(), NOW()
                        )
                        """
                    ),
                    {
                        "id": f"direct-closed-period-{uuid4().hex}",
                        "org": tenant["organization_id"],
                        "year": tenant["fiscal_year_id"],
                    },
                )
        assert getattr(closed_insert.value.orig, "sqlstate", None) == "23514"

        status = await session.scalar(
            text(
                "SELECT status::text FROM fiscal_periods "
                "WHERE organization_id = :org AND id = :period"
            ),
            {"org": tenant["organization_id"], "period": tenant["period_id"]},
        )
        assert status == "OPEN"


@pytest.mark.parametrize("intermediate_status", ["CLOSING", "LOCKED"])
@pytest.mark.asyncio
async def test_period_status_cannot_be_closed_from_intermediate_state_without_close_event(
    intermediate_status: str,
):
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        await session.execute(
            text(
                "UPDATE fiscal_periods SET status = :status "
                "WHERE organization_id = :org AND id = :period"
            ),
            {
                "status": intermediate_status,
                "org": tenant["organization_id"],
                "period": tenant["period_id"],
            },
        )

        with pytest.raises(DBAPIError) as blocked:
            async with session.begin_nested():
                await session.execute(
                    text(
                        "UPDATE fiscal_periods SET status = 'CLOSED' "
                        "WHERE organization_id = :org AND id = :period"
                    ),
                    {
                        "org": tenant["organization_id"],
                        "period": tenant["period_id"],
                    },
                )
        assert getattr(blocked.value.orig, "sqlstate", None) == "23514"
        status = await session.scalar(
            text(
                "SELECT status::text FROM fiscal_periods "
                "WHERE organization_id = :org AND id = :period"
            ),
            {"org": tenant["organization_id"], "period": tenant["period_id"]},
        )
        assert status == intermediate_status


@pytest.mark.asyncio
async def test_reopen_requires_fresh_audit_evidence_and_database_guard():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        await close_period_with_approved_run(
            session, tenant, "Initial approved closure for reopen guard"
        )

        with pytest.raises(DBAPIError) as blocked_without_event:
            async with session.begin_nested():
                await session.execute(
                    text(
                        "UPDATE fiscal_periods SET status = 'OPEN' "
                        "WHERE organization_id = :org AND id = :period"
                    ),
                    {
                        "org": tenant["organization_id"],
                        "period": tenant["period_id"],
                    },
                )
        assert getattr(blocked_without_event.value.orig, "sqlstate", None) == "23514"

        reopened = await FiscalPeriodService(session).reopen_period(
            tenant["organization_id"],
            tenant["period_id"],
            tenant["owner_id"],
            FiscalPeriodReopen(reason="Approved correction of source evidence"),
        )
        assert reopened.status.value == "OPEN"
        reopen_action = await session.scalar(
            text(
                "SELECT action FROM audit_logs "
                "WHERE organization_id = :org AND entity_type = 'fiscal_period' "
                "AND entity_id = :period AND action = 'FISCAL_PERIOD_REOPENED' "
                "ORDER BY sequence_no DESC LIMIT 1"
            ),
            {"org": tenant["organization_id"], "period": tenant["period_id"]},
        )
        assert reopen_action == "FISCAL_PERIOD_REOPENED"

        await close_period_with_approved_run(
            session, tenant, "Second approved closure after reopening"
        )
        with pytest.raises(DBAPIError) as blocked_by_old_event:
            async with session.begin_nested():
                await session.execute(
                    text(
                        "UPDATE fiscal_periods SET status = 'OPEN' "
                        "WHERE organization_id = :org AND id = :period"
                    ),
                    {
                        "org": tenant["organization_id"],
                        "period": tenant["period_id"],
                    },
                )
        assert getattr(blocked_by_old_event.value.orig, "sqlstate", None) == "23514"
        status = await session.scalar(
            text(
                "SELECT status::text FROM fiscal_periods "
                "WHERE organization_id = :org AND id = :period"
            ),
            {"org": tenant["organization_id"], "period": tenant["period_id"]},
        )
        assert status == "CLOSED"


@pytest.mark.asyncio
async def test_close_refuses_an_approved_snapshot_that_changes_before_final_close():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        close_service = FiscalPeriodCloseRunService(session)
        run = await close_service.create(
            tenant["organization_id"],
            tenant["period_id"],
            tenant["creator_id"],
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )
        approved = await close_service.decide(
            tenant["organization_id"],
            tenant["period_id"],
            run.id,
            tenant["reviewer_id"],
            FiscalPeriodCloseRunDecision(
                request_id=uuid4(),
                approve=True,
                reason="Independent approval before the final close attempt",
            ),
        )
        assert approved.status == "APPROVED"

        session.add(
            JournalEntry(
                id=f"close-after-approval-draft-{uuid4().hex}",
                organization_id=tenant["organization_id"],
                fiscal_period_id=tenant["period_id"],
                entry_date=date(2026, 12, 20),
                description="Disposable source mutation after approval",
                idempotency_key=f"close-after-approval-key-{uuid4().hex}",
                idempotency_hash="d" * 64,
                status=JournalEntryStatus.DRAFT,
                created_by=tenant["creator_id"],
            )
        )
        await session.flush()

        with pytest.raises(HTTPException) as stale:
            await FiscalPeriodService(session).close_period(
                tenant["organization_id"], tenant["period_id"], tenant["owner_id"]
            )
        assert stale.value.status_code == 409
        assert "source data changed after approval" in stale.value.detail.lower()

        current = await close_service.get(
            tenant["organization_id"], tenant["period_id"], run.id
        )
        assert current.status == "STALE"
        assert current.events[-1].event_type == "STALE"
        assert current.is_current is False
        period_status = await session.scalar(
            text(
                "SELECT status::text FROM fiscal_periods "
                "WHERE organization_id = :org AND id = :period"
            ),
            {"org": tenant["organization_id"], "period": tenant["period_id"]},
        )
        assert period_status == "OPEN"


@pytest.mark.asyncio
async def test_close_run_approval_records_stale_snapshot_when_financial_state_changes():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        service = FiscalPeriodCloseRunService(session)
        run = await service.create(
            tenant["organization_id"], tenant["period_id"],
            tenant["creator_id"], FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )

        session.add(
            JournalEntry(
                id=f"close-run-draft-{uuid4().hex}",
                organization_id=tenant["organization_id"],
                fiscal_period_id=tenant["period_id"],
                entry_date=date(2026, 12, 15),
                description="Disposable draft used to prove snapshot invalidation",
                idempotency_key=f"close-run-key-{uuid4().hex}",
                idempotency_hash="a" * 64,
                status=JournalEntryStatus.DRAFT,
                created_by=tenant["creator_id"],
            )
        )
        await session.flush()

        current = await service.get(tenant["organization_id"], tenant["period_id"], run.id)
        assert current.is_current is False

        decision = FiscalPeriodCloseRunDecision(
            request_id=uuid4(),
            approve=True,
            reason="Attempted approval after the underlying checklist changed",
        )
        with pytest.raises(HTTPException) as stale:
            await service.decide(
                tenant["organization_id"], tenant["period_id"],
                run.id, tenant["reviewer_id"], decision,
            )
        assert stale.value.status_code == 409

        final = await service.get(tenant["organization_id"], tenant["period_id"], run.id)
        assert final.status == "STALE"
        assert final.events[-1].event_type == "STALE"
        assert final.is_current is False



@pytest.mark.asyncio
async def test_ar_source_change_after_close_run_capture_marks_snapshot_stale():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        customer_id = f"close-run-ar-customer-{uuid4().hex}"
        await session.execute(
            text(
                """
                INSERT INTO customers (
                    id, organization_id, code, legal_name, is_active, created_by, updated_by
                ) VALUES (
                    :id, :organization_id, 'C-AR-CLOSE', 'Close-run AR customer',
                    TRUE, :created_by, :created_by
                )
                """
            ),
            {
                "id": customer_id,
                "organization_id": tenant["organization_id"],
                "created_by": tenant["creator_id"],
            },
        )

        close_service = FiscalPeriodCloseRunService(session)
        run = await close_service.create(
            tenant["organization_id"],
            tenant["period_id"],
            tenant["creator_id"],
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )

        receipt = await CustomerReceiptService(session).create(
            tenant["organization_id"],
            tenant["creator_id"],
            CustomerReceiptCreate(
                customer_id=customer_id,
                receipt_number=f"RCPT-CLOSE-{uuid4().hex[:12]}",
                receipt_date=date(2026, 12, 15),
                currency_code="XAF",
                amount=Decimal("25.00"),
            ),
        )
        assert receipt["unapplied_amount"] == Decimal("25.00")

        decision = FiscalPeriodCloseRunDecision(
            request_id=uuid4(),
            approve=True,
            reason="Attempt approval after an AR source mutation",
        )
        with pytest.raises(HTTPException) as stale:
            await close_service.decide(
                tenant["organization_id"],
                tenant["period_id"],
                run.id,
                tenant["reviewer_id"],
                decision,
            )
        assert stale.value.status_code == 409

        current = await close_service.get(
            tenant["organization_id"], tenant["period_id"], run.id
        )
        assert current.status == "STALE"
        assert current.events[-1].event_type == "STALE"
        assert current.is_current is False
        assert await AuditLogRepository(session).verify_organization_chain(
            tenant["organization_id"]
        )


@pytest.mark.asyncio
async def test_ar_source_mutations_are_guarded_by_open_period_at_service_and_database_layers():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        organization_id = tenant["organization_id"]
        creator_id = tenant["creator_id"]
        reviewer_id = tenant["reviewer_id"]
        customer_id = f"close-run-ar-guard-customer-{uuid4().hex}"
        draft_invoice_id = f"close-run-ar-draft-{uuid4().hex}"
        issued_invoice_id = f"close-run-ar-issued-{uuid4().hex}"
        receipt_id = f"close-run-ar-receipt-{uuid4().hex}"
        allocation_id = f"close-run-ar-allocation-{uuid4().hex}"

        await session.execute(
            text(
                """
                INSERT INTO customers (
                    id, organization_id, code, legal_name, is_active, created_by, updated_by
                ) VALUES (
                    :id, :organization_id, 'C-AR-GUARD', 'AR guard customer',
                    TRUE, :created_by, :created_by
                )
                """
            ),
            {
                "id": customer_id,
                "organization_id": organization_id,
                "created_by": creator_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO customer_invoices (
                    id, organization_id, customer_id, invoice_number,
                    invoice_date, due_date, currency_code, subtotal, tax_amount,
                    total_amount, status, created_by, updated_by
                ) VALUES (
                    :id, :organization_id, :customer_id, 'INV-AR-DRAFT',
                    DATE '2026-12-10', DATE '2026-12-30', 'XAF',
                    100.00, 0.00, 100.00, 'DRAFT', :creator_id, :creator_id
                )
                """
            ),
            {
                "id": draft_invoice_id,
                "organization_id": organization_id,
                "customer_id": customer_id,
                "creator_id": creator_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO customer_invoices (
                    id, organization_id, customer_id, invoice_number,
                    invoice_date, due_date, currency_code, subtotal, tax_amount,
                    total_amount, status, issued_by, issued_at, created_by, updated_by
                ) VALUES (
                    :id, :organization_id, :customer_id, 'INV-AR-ISSUED',
                    DATE '2026-12-11', DATE '2026-12-30', 'XAF',
                    100.00, 0.00, 100.00, 'ISSUED', :reviewer_id,
                    TIMESTAMPTZ '2026-12-01 10:00:00+00', :creator_id, :creator_id
                )
                """
            ),
            {
                "id": issued_invoice_id,
                "organization_id": organization_id,
                "customer_id": customer_id,
                "reviewer_id": reviewer_id,
                "creator_id": creator_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO customer_receipts (
                    id, organization_id, customer_id, receipt_number,
                    receipt_date, currency_code, amount, created_by
                ) VALUES (
                    :id, :organization_id, :customer_id, 'RCPT-AR-GUARD',
                    DATE '2026-12-15', 'XAF', 50.00, :creator_id
                )
                """
            ),
            {
                "id": receipt_id,
                "organization_id": organization_id,
                "customer_id": customer_id,
                "creator_id": creator_id,
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO customer_receipt_allocations (
                    id, organization_id, receipt_id, invoice_id, customer_id,
                    amount, idempotency_key, idempotency_hash, allocated_by, allocated_at
                ) VALUES (
                    :id, :organization_id, :receipt_id, :invoice_id, :customer_id,
                    20.00, :idempotency_key, :idempotency_hash, :allocated_by,
                    TIMESTAMPTZ '2026-12-15 11:00:00+00'
                )
                """
            ),
            {
                "id": allocation_id,
                "organization_id": organization_id,
                "receipt_id": receipt_id,
                "invoice_id": issued_invoice_id,
                "customer_id": customer_id,
                "idempotency_key": f"ar-guard-{uuid4().hex}",
                "idempotency_hash": "a" * 64,
                "allocated_by": creator_id,
            },
        )

        await close_period_with_approved_run(
            session,
            tenant,
            "Independent sign-off after the AR source-lock fixture was prepared",
        )

        with pytest.raises(HTTPException) as service_block:
            await CustomerInvoiceService(session).issue(
                organization_id, draft_invoice_id, reviewer_id
            )
        assert service_block.value.status_code == 409

        trigger_rows = await session.execute(
            text(
                """
                SELECT tgname
                  FROM pg_trigger
                 WHERE NOT tgisinternal
                   AND tgrelid IN (
                       'public.customer_invoices'::regclass,
                       'public.customer_receipts'::regclass,
                       'public.customer_receipt_allocations'::regclass,
                       'public.customer_receipt_allocation_reversals'::regclass
                   )
                """
            )
        )
        trigger_names = {row[0] for row in trigger_rows}
        assert {
            "trg_00_customer_invoice_period_lock",
            "trg_00_customer_receipt_period_lock",
            "trg_00_customer_receipt_allocation_period_lock",
            "trg_00_customer_receipt_allocation_reversal_period_lock",
        }.issubset(trigger_names)

        async def assert_period_guard(statement: str, params: dict[str, str]) -> None:
            with pytest.raises(DBAPIError) as blocked:
                async with session.begin_nested():
                    await session.execute(text(statement), params)
            assert getattr(blocked.value.orig, "sqlstate", None) == "23514"

        await assert_period_guard(
            """
            INSERT INTO customer_invoices (
                id, organization_id, customer_id, invoice_number,
                invoice_date, due_date, currency_code, subtotal, tax_amount,
                total_amount, created_by, updated_by
            ) VALUES (
                :id, :organization_id, :customer_id, 'INV-AR-CLOSED',
                DATE '2026-12-16', DATE '2026-12-30', 'XAF',
                10.00, 0.00, 10.00, :actor_id, :actor_id
            )
            """,
            {
                "id": f"close-run-ar-closed-invoice-{uuid4().hex}",
                "organization_id": organization_id,
                "customer_id": customer_id,
                "actor_id": creator_id,
            },
        )
        await assert_period_guard(
            "UPDATE customer_invoices SET due_date = DATE '2026-12-29' WHERE id = :id",
            {"id": draft_invoice_id},
        )
        await assert_period_guard(
            "DELETE FROM customer_invoices WHERE id = :id",
            {"id": draft_invoice_id},
        )
        await assert_period_guard(
            """
            INSERT INTO customer_receipts (
                id, organization_id, customer_id, receipt_number,
                receipt_date, currency_code, amount, created_by
            ) VALUES (
                :id, :organization_id, :customer_id, 'RCPT-AR-CLOSED',
                DATE '2026-12-17', 'XAF', 10.00, :actor_id
            )
            """,
            {
                "id": f"close-run-ar-closed-receipt-{uuid4().hex}",
                "organization_id": organization_id,
                "customer_id": customer_id,
                "actor_id": creator_id,
            },
        )
        await assert_period_guard(
            """
            INSERT INTO customer_receipt_allocations (
                id, organization_id, receipt_id, invoice_id, customer_id,
                amount, idempotency_key, idempotency_hash, allocated_by, allocated_at
            ) VALUES (
                :id, :organization_id, :receipt_id, :invoice_id, :customer_id,
                5.00, :idempotency_key, :idempotency_hash, :actor_id, now()
            )
            """,
            {
                "id": f"close-run-ar-closed-allocation-{uuid4().hex}",
                "organization_id": organization_id,
                "receipt_id": receipt_id,
                "invoice_id": issued_invoice_id,
                "customer_id": customer_id,
                "idempotency_key": f"close-run-ar-closed-key-{uuid4().hex}",
                "idempotency_hash": "b" * 64,
                "actor_id": creator_id,
            },
        )
        await assert_period_guard(
            """
            INSERT INTO customer_receipt_allocation_reversals (
                id, organization_id, allocation_id, receipt_id, invoice_id,
                customer_id, amount, reason, reversed_by, reversed_at
            ) VALUES (
                :id, :organization_id, :allocation_id, :receipt_id, :invoice_id,
                :customer_id, 20.00, 'Reversal attempted after period close',
                :actor_id, now()
            )
            """,
            {
                "id": f"close-run-ar-closed-reversal-{uuid4().hex}",
                "organization_id": organization_id,
                "allocation_id": allocation_id,
                "receipt_id": receipt_id,
                "invoice_id": issued_invoice_id,
                "customer_id": customer_id,
                "actor_id": reviewer_id,
            },
        )



@pytest.mark.asyncio
async def test_ap_source_mutations_are_serialized_with_period_close_and_closed_period_guards():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        organization_id = tenant["organization_id"]
        creator_id = tenant["creator_id"]
        reviewer_id = tenant["reviewer_id"]
        supplier_id = f"close-run-ap-supplier-{uuid4().hex}"

        await session.execute(
            text(
                """
                INSERT INTO suppliers (
                    id, organization_id, code, legal_name, is_active, created_by, updated_by
                ) VALUES (
                    :id, :organization_id, :code, 'Close-run AP supplier',
                    TRUE, :actor_id, :actor_id
                )
                """
            ),
            {
                "id": supplier_id,
                "organization_id": organization_id,
                "code": f"S{uuid4().hex[:12].upper()}",
                "actor_id": creator_id,
            },
        )

        invoice_service = SupplierInvoiceService(session)
        approved_invoice = await invoice_service.create(
            organization_id,
            creator_id,
            SupplierInvoiceCreate(
                supplier_id=supplier_id,
                invoice_number=f"AP-CLOSE-APPROVED-{uuid4().hex[:10]}",
                invoice_date=date(2026, 12, 5),
                due_date=date(2026, 12, 25),
                currency_code="XAF",
                subtotal=Decimal("100.00"),
                tax_amount=Decimal("0.00"),
                total_amount=Decimal("100.00"),
            ),
        )
        approved_invoice_id = approved_invoice.id
        await invoice_service.approve(organization_id, approved_invoice_id, reviewer_id)

        payment_service = SupplierPaymentService(session)
        payment_one = await payment_service.record_payment(
            organization_id,
            creator_id,
            SupplierPaymentCreate(
                supplier_id=supplier_id,
                payment_reference=f"AP-CLOSE-PAY-1-{uuid4().hex[:8]}",
                payment_date=date(2026, 12, 10),
                currency_code="XAF",
                amount=Decimal("50.00"),
                payment_method=SupplierPaymentMethod.BANK_TRANSFER,
            ),
            idempotency_key=f"ap-close-payment-1-{uuid4().hex}",
        )
        allocation_key = f"ap-close-allocation-retry-{uuid4().hex}"
        allocation = await payment_service.allocate(
            organization_id,
            creator_id,
            payment_one["id"],
            SupplierPaymentAllocationCreate(
                invoice_id=approved_invoice_id,
                amount=Decimal("10.00"),
            ),
            allocation_key,
        )
        allocation_id = allocation.id

        payment_two = await payment_service.record_payment(
            organization_id,
            creator_id,
            SupplierPaymentCreate(
                supplier_id=supplier_id,
                payment_reference=f"AP-CLOSE-PAY-2-{uuid4().hex[:8]}",
                payment_date=date(2026, 12, 11),
                currency_code="XAF",
                amount=Decimal("25.00"),
                payment_method=SupplierPaymentMethod.BANK_TRANSFER,
            ),
            idempotency_key=f"ap-close-payment-2-{uuid4().hex}",
        )
        reversal_key = f"ap-close-reversal-retry-{uuid4().hex}"
        reversed_payment = await payment_service.reverse(
            organization_id,
            reviewer_id,
            payment_two["id"],
            SupplierPaymentReverse(reason="Technical fixture for exact retry after period close"),
            reversal_key,
        )
        assert reversed_payment["status"] == "REVERSED"

        close_service = FiscalPeriodCloseRunService(session)
        run = await close_service.create(
            organization_id,
            tenant["period_id"],
            creator_id,
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )

        draft_invoice = await invoice_service.create(
            organization_id,
            creator_id,
            SupplierInvoiceCreate(
                supplier_id=supplier_id,
                invoice_number=f"AP-CLOSE-DRAFT-{uuid4().hex[:10]}",
                invoice_date=date(2026, 12, 18),
                due_date=date(2026, 12, 30),
                currency_code="XAF",
                subtotal=Decimal("40.00"),
                tax_amount=Decimal("0.00"),
                total_amount=Decimal("40.00"),
            ),
        )
        draft_invoice_id = draft_invoice.id

        with pytest.raises(HTTPException) as stale:
            await close_service.decide(
                organization_id,
                tenant["period_id"],
                run.id,
                reviewer_id,
                FiscalPeriodCloseRunDecision(
                    request_id=uuid4(),
                    approve=True,
                    reason="Attempt approval after a supplier invoice source mutation",
                ),
            )
        assert stale.value.status_code == 409
        current = await close_service.get(organization_id, tenant["period_id"], run.id)
        assert current.status == "STALE"
        assert current.events[-1].event_type == "STALE"
        assert current.is_current is False

        await close_period_with_approved_run(
            session,
            tenant,
            "Independent sign-off after the AP source-lock fixture was prepared",
        )

        with pytest.raises(HTTPException) as invoice_update_block:
            await invoice_service.update(
                organization_id,
                draft_invoice_id,
                creator_id,
                SupplierInvoiceUpdate(due_date=date(2026, 12, 29)),
            )
        assert invoice_update_block.value.status_code == 409

        with pytest.raises(HTTPException) as invoice_approval_block:
            await invoice_service.approve(organization_id, draft_invoice_id, reviewer_id)
        assert invoice_approval_block.value.status_code == 409

        with pytest.raises(HTTPException) as invoice_cancel_block:
            await invoice_service.cancel(organization_id, draft_invoice_id, reviewer_id)
        assert invoice_cancel_block.value.status_code == 409

        with pytest.raises(HTTPException) as invoice_create_block:
            await invoice_service.create(
                organization_id,
                creator_id,
                SupplierInvoiceCreate(
                    supplier_id=supplier_id,
                    invoice_number=f"AP-CLOSE-REJECTED-{uuid4().hex[:10]}",
                    invoice_date=date(2026, 12, 19),
                    due_date=date(2026, 12, 30),
                    currency_code="XAF",
                    subtotal=Decimal("10.00"),
                    tax_amount=Decimal("0.00"),
                    total_amount=Decimal("10.00"),
                ),
            )
        assert invoice_create_block.value.status_code == 409

        with pytest.raises(HTTPException) as payment_create_block:
            await payment_service.record_payment(
                organization_id,
                creator_id,
                SupplierPaymentCreate(
                    supplier_id=supplier_id,
                    payment_reference=f"AP-CLOSE-REJECTED-PAY-{uuid4().hex[:8]}",
                    payment_date=date(2026, 12, 20),
                    currency_code="XAF",
                    amount=Decimal("10.00"),
                    payment_method=SupplierPaymentMethod.BANK_TRANSFER,
                ),
                idempotency_key=f"ap-close-rejected-payment-{uuid4().hex}",
            )
        assert payment_create_block.value.status_code == 409

        with pytest.raises(HTTPException) as allocation_block:
            await payment_service.allocate(
                organization_id,
                creator_id,
                payment_one["id"],
                SupplierPaymentAllocationCreate(
                    invoice_id=approved_invoice_id,
                    amount=Decimal("10.00"),
                ),
                idempotency_key=f"ap-close-rejected-allocation-{uuid4().hex}",
            )
        assert allocation_block.value.status_code == 409

        with pytest.raises(HTTPException) as payment_reversal_block:
            await payment_service.reverse(
                organization_id,
                reviewer_id,
                payment_one["id"],
                SupplierPaymentReverse(reason="Attempted reversal after period close"),
                idempotency_key=f"ap-close-rejected-reversal-{uuid4().hex}",
            )
        assert payment_reversal_block.value.status_code == 409

        exact_allocation_retry = await payment_service.allocate(
            organization_id,
            creator_id,
            payment_one["id"],
            SupplierPaymentAllocationCreate(
                invoice_id=approved_invoice_id,
                amount=Decimal("10.00"),
            ),
            allocation_key,
        )
        assert exact_allocation_retry.id == allocation_id

        exact_reversal_retry = await payment_service.reverse(
            organization_id,
            reviewer_id,
            payment_two["id"],
            SupplierPaymentReverse(reason="Technical fixture for exact retry after period close"),
            reversal_key,
        )
        assert exact_reversal_retry["status"] == "REVERSED"

        trigger_rows = await session.execute(
            text(
                """
                SELECT tgname
                  FROM pg_trigger
                 WHERE NOT tgisinternal
                   AND tgrelid IN (
                       'public.supplier_invoices'::regclass,
                       'public.supplier_payments'::regclass,
                       'public.supplier_payment_allocations'::regclass,
                       'public.supplier_payment_reversals'::regclass
                   )
                """
            )
        )
        trigger_names = {row[0] for row in trigger_rows}
        assert {
            "trg_00_supplier_invoice_period_lock",
            "trg_00_supplier_payment_period_lock",
            "trg_00_supplier_payment_allocation_period_lock",
            "trg_00_supplier_payment_reversal_period_lock",
        }.issubset(trigger_names)

        async def assert_period_guard(statement: str, params: dict[str, str]) -> None:
            with pytest.raises(DBAPIError) as blocked:
                async with session.begin_nested():
                    await session.execute(text(statement), params)
            assert getattr(blocked.value.orig, "sqlstate", None) == "23514"

        await assert_period_guard(
            """
            INSERT INTO supplier_invoices (
                id, organization_id, supplier_id, invoice_number,
                invoice_date, due_date, currency_code, subtotal, tax_amount,
                total_amount, status, created_by, updated_by
            ) VALUES (
                :id, :organization_id, :supplier_id, 'AP-CLOSED-DIRECT-INSERT',
                DATE '2026-12-21', DATE '2026-12-30', 'XAF',
                5.00, 0.00, 5.00, 'DRAFT', :actor_id, :actor_id
            )
            """,
            {
                "id": f"close-run-ap-closed-invoice-{uuid4().hex}",
                "organization_id": organization_id,
                "supplier_id": supplier_id,
                "actor_id": creator_id,
            },
        )
        await assert_period_guard(
            "UPDATE supplier_invoices SET due_date = DATE '2026-12-29' WHERE organization_id = :org AND id = :id",
            {"org": organization_id, "id": draft_invoice_id},
        )
        await assert_period_guard(
            "DELETE FROM supplier_invoices WHERE organization_id = :org AND id = :id",
            {"org": organization_id, "id": draft_invoice_id},
        )
        await assert_period_guard(
            """
            INSERT INTO supplier_payments (
                id, organization_id, supplier_id, payment_reference, payment_date,
                currency_code, amount, payment_method, idempotency_key, created_by
            ) VALUES (
                :id, :organization_id, :supplier_id, 'AP-CLOSED-DIRECT-PAY',
                DATE '2026-12-22', 'XAF', 5.00, 'BANK_TRANSFER',
                :idempotency_key, :actor_id
            )
            """,
            {
                "id": f"close-run-ap-closed-payment-{uuid4().hex}",
                "organization_id": organization_id,
                "supplier_id": supplier_id,
                "idempotency_key": f"ap-close-direct-payment-{uuid4().hex}",
                "actor_id": creator_id,
            },
        )
        await assert_period_guard(
            """
            INSERT INTO supplier_payment_allocations (
                id, organization_id, payment_id, invoice_id, supplier_id,
                amount, idempotency_key, created_by
            ) VALUES (
                :id, :organization_id, :payment_id, :invoice_id, :supplier_id,
                1.00, :idempotency_key, :actor_id
            )
            """,
            {
                "id": f"close-run-ap-closed-allocation-{uuid4().hex}",
                "organization_id": organization_id,
                "payment_id": payment_one["id"],
                "invoice_id": approved_invoice_id,
                "supplier_id": supplier_id,
                "idempotency_key": f"ap-close-direct-allocation-{uuid4().hex}",
                "actor_id": creator_id,
            },
        )
        await assert_period_guard(
            """
            INSERT INTO supplier_payment_reversals (
                id, organization_id, payment_id, idempotency_key,
                reason, reversed_by, reversed_at
            ) VALUES (
                :id, :organization_id, :payment_id, :idempotency_key,
                'Direct SQL reversal after period close', :actor_id, now()
            )
            """,
            {
                "id": f"close-run-ap-closed-reversal-{uuid4().hex}",
                "organization_id": organization_id,
                "payment_id": payment_one["id"],
                "idempotency_key": f"ap-close-direct-reversal-{uuid4().hex}",
                "actor_id": reviewer_id,
            },
        )

        assert await AuditLogRepository(session).verify_organization_chain(organization_id)

@pytest.mark.asyncio
async def test_treasury_bank_statement_imports_are_serialized_with_period_close_and_closed_period_guards():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        organization_id = tenant["organization_id"]
        creator_id = tenant["creator_id"]
        reviewer_id = tenant["reviewer_id"]
        suffix = uuid4().hex
        ledger_account_id = f"close-run-bank-ledger-{suffix}"
        bank_account_id = f"close-run-bank-account-{suffix}"

        await session.execute(
            text(
                """
                INSERT INTO accounts (
                    id, organization_id, code, name, is_active, account_type, level, path
                ) VALUES (
                    :id, :organization_id, :code, 'Close-run bank ledger account',
                    TRUE, 'ASSET', 1, '/BANK/'
                )
                """
            ),
            {
                "id": ledger_account_id,
                "organization_id": organization_id,
                "code": f"B{suffix[:10].upper()}",
            },
        )
        await session.execute(
            text(
                """
                INSERT INTO treasury_bank_accounts (
                    id, organization_id, ledger_account_id, bank_name, account_name,
                    currency_code, is_active, created_by
                ) VALUES (
                    :id, :organization_id, :ledger_account_id, 'Integration bank',
                    'Period-lock account', 'XAF', TRUE, :created_by
                )
                """
            ),
            {
                "id": bank_account_id,
                "organization_id": organization_id,
                "ledger_account_id": ledger_account_id,
                "created_by": creator_id,
            },
        )

        def statement(external_id: str, transaction_date: str, amount: str = "100.00") -> bytes:
            return (
                "external_id,transaction_date,value_date,amount,description,reference\n"
                f"{external_id},{transaction_date},,{amount},Statement movement,{external_id}\n"
            ).encode("utf-8")

        import_service = BankStatementImportService(session)
        first_content = statement("TREASURY-CLOSE-1", "2026-12-10")
        first_import = await import_service.import_csv(
            organization_id,
            creator_id,
            bank_account_id,
            f"treasury-close-import-1-{suffix}",
            "statement-1.csv",
            first_content,
        )
        first_import_id = first_import["id"]

        close_service = FiscalPeriodCloseRunService(session)
        close_run = await close_service.create(
            organization_id,
            tenant["period_id"],
            creator_id,
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )

        second_content = statement("TREASURY-CLOSE-2", "2026-12-11", "75.00")
        await import_service.import_csv(
            organization_id,
            creator_id,
            bank_account_id,
            f"treasury-close-import-2-{suffix}",
            "statement-2.csv",
            second_content,
        )

        with pytest.raises(HTTPException) as stale:
            await close_service.decide(
                organization_id,
                tenant["period_id"],
                close_run.id,
                reviewer_id,
                FiscalPeriodCloseRunDecision(
                    request_id=uuid4(),
                    approve=True,
                    reason="Review after a new bank-statement movement was imported",
                    acknowledge_review_items=True,
                ),
            )
        assert stale.value.status_code == 409
        current = await close_service.get(
            organization_id,
            tenant["period_id"],
            close_run.id,
        )
        assert current.status == "STALE"
        assert current.events[-1].event_type == "STALE"
        assert current.is_current is False

        await close_period_with_approved_run(
            session,
            tenant,
            "Independent sign-off after the Treasury import source-lock fixture was prepared",
        )

        # An exact retry is read-only and remains available after close.
        retried = await import_service.import_csv(
            organization_id,
            creator_id,
            bank_account_id,
            f"treasury-close-import-1-{suffix}",
            "statement-1.csv",
            first_content,
        )
        assert retried["id"] == first_import_id

        # A new import is blocked even when every row would otherwise be a duplicate.
        with pytest.raises(HTTPException) as service_block:
            await import_service.import_csv(
                organization_id,
                creator_id,
                bank_account_id,
                f"treasury-close-duplicate-import-{suffix}",
                "duplicate-statement.csv",
                first_content,
            )
        assert service_block.value.status_code == 409

        with pytest.raises(HTTPException) as new_movement_block:
            await import_service.import_csv(
                organization_id,
                creator_id,
                bank_account_id,
                f"treasury-close-import-3-{suffix}",
                "statement-3.csv",
                statement("TREASURY-CLOSE-3", "2026-12-12", "25.00"),
            )
        assert new_movement_block.value.status_code == 409

        trigger_rows = await session.execute(
            text(
                """
                SELECT tgname
                  FROM pg_trigger
                 WHERE NOT tgisinternal
                   AND tgrelid IN (
                       'public.bank_transactions'::regclass,
                       'public.bank_statement_import_lines'::regclass
                   )
                """
            )
        )
        trigger_names = {row[0] for row in trigger_rows}
        assert {
            "trg_00_bank_transaction_period_lock",
            "trg_00_bank_statement_import_line_period_lock",
        }.issubset(trigger_names)

        bank_row = (
            await session.execute(
                text(
                    """
                    SELECT id, row_hash
                      FROM bank_transactions
                     WHERE organization_id = :org
                       AND external_id = 'TREASURY-CLOSE-1'
                    """
                ),
                {"org": organization_id},
            )
        ).one()

        async def assert_period_guard(statement_sql: str, params: dict[str, object]) -> None:
            with pytest.raises(DBAPIError) as blocked:
                async with session.begin_nested():
                    await session.execute(text(statement_sql), params)
            assert getattr(blocked.value.orig, "sqlstate", None) == "23514"

        await assert_period_guard(
            """
            INSERT INTO bank_transactions (
                id, organization_id, treasury_bank_account_id, source_import_id,
                transaction_date, value_date, amount, description, reference,
                external_id, row_hash, running_balance
            ) VALUES (
                :id, :org, :bank_account, :source_import,
                DATE '2026-12-12', NULL, 25.00, 'Direct SQL movement', NULL,
                :external_id, :row_hash, NULL
            )
            """,
            {
                "id": f"close-run-bank-direct-{suffix}",
                "org": organization_id,
                "bank_account": bank_account_id,
                "source_import": first_import_id,
                "external_id": f"TREASURY-DIRECT-{suffix}",
                "row_hash": "c" * 64,
            },
        )
        await assert_period_guard(
            """
            INSERT INTO bank_statement_import_lines (
                id, organization_id, statement_import_id, line_number,
                external_id, bank_transaction_id, row_hash, status
            ) VALUES (
                :id, :org, :import_id, 99,
                'TREASURY-CLOSE-1', :transaction_id, :row_hash, 'DUPLICATE'
            )
            """,
            {
                "id": f"close-run-bank-line-direct-{suffix}",
                "org": organization_id,
                "import_id": first_import_id,
                "transaction_id": bank_row.id,
                "row_hash": bank_row.row_hash,
            },
        )


@pytest.mark.asyncio
async def test_database_rejects_close_event_after_source_revision_and_ledger_gate_change():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        organization_id = tenant["organization_id"]
        period_id = tenant["period_id"]
        creator_id = tenant["creator_id"]
        reviewer_id = tenant["reviewer_id"]
        owner_id = tenant["owner_id"]

        close_service = FiscalPeriodCloseRunService(session)
        run = await close_service.create(
            organization_id,
            period_id,
            creator_id,
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )
        assert run.source_revision == 0

        approval_request_id = uuid4()
        approved = await close_service.decide(
            organization_id,
            period_id,
            run.id,
            reviewer_id,
            FiscalPeriodCloseRunDecision(
                request_id=approval_request_id,
                approve=True,
                reason="Approve the captured close snapshot before the source mutation",
            ),
        )
        assert approved.status == "APPROVED"
        assert approved.source_revision == run.source_revision

        journal_id = f"close-run-post-approval-draft-{uuid4().hex}"
        idempotency_key = f"close-run-post-approval-draft-{uuid4().hex}"
        await session.execute(
            text(
                """
                INSERT INTO journal_entries (
                    id, organization_id, fiscal_period_id, entry_date,
                    reference, description, status, idempotency_key,
                    idempotency_hash, created_by, created_at, updated_at
                ) VALUES (
                    :id, :organization_id, :period_id, DATE '2026-12-15',
                    NULL, 'Draft inserted after close approval', 'DRAFT',
                    :idempotency_key, :idempotency_hash, :created_by, NOW(), NOW()
                )
                """
            ),
            {
                "id": journal_id,
                "organization_id": organization_id,
                "period_id": period_id,
                "idempotency_key": idempotency_key,
                "idempotency_hash": "a" * 64,
                "created_by": creator_id,
            },
        )

        current_revision = await session.scalar(
            text(
                "SELECT source_revision FROM fiscal_periods "
                "WHERE organization_id = :org AND id = :period"
            ),
            {"org": organization_id, "period": period_id},
        )
        assert current_revision > run.source_revision
        ledger_gate_passed = await session.scalar(
            text("SELECT fip_period_ledger_gate_passed(:org, :period)"),
            {"org": organization_id, "period": period_id},
        )
        assert ledger_gate_passed is False

        with pytest.raises(DBAPIError) as direct_close_blocked:
            async with session.begin_nested():
                await session.execute(
                    text(
                        """
                        INSERT INTO fiscal_period_close_run_events (
                            id, created_at, updated_at, organization_id, close_run_id,
                            sequence_number, request_id, event_type, reason,
                            actor_id, acknowledge_review_items
                        ) VALUES (
                            :id, NOW(), NOW(), :org, :run_id, 3, :request_id,
                            'CLOSED', 'Direct SQL close attempt after source mutation',
                            :actor_id, FALSE
                        )
                        """
                    ),
                    {
                        "id": f"close-run-direct-closed-event-{uuid4().hex}",
                        "org": organization_id,
                        "run_id": run.id,
                        "request_id": str(approval_request_id),
                        "actor_id": owner_id,
                    },
                )
        assert getattr(direct_close_blocked.value.orig, "sqlstate", None) == "23514"

        with pytest.raises(HTTPException) as service_close_blocked:
            await FiscalPeriodService(session).close_period(
                organization_id,
                period_id,
                owner_id,
            )
        assert service_close_blocked.value.status_code == 409

        current = await close_service.get(organization_id, period_id, run.id)
        assert current.status == "STALE"
        assert current.is_current is False
        period_status = await session.scalar(
            text(
                "SELECT status::text FROM fiscal_periods "
                "WHERE organization_id = :org AND id = :period"
            ),
            {"org": organization_id, "period": period_id},
        )
        assert period_status == "OPEN"

@pytest.mark.asyncio
async def test_source_revision_invalidates_unchanged_snapshot_and_guards_supplier_invoice_mutations_after_close():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")
        tenant = await create_tenant(session)
        organization_id = tenant["organization_id"]
        supplier_id = f"close-run-revision-supplier-{uuid4().hex}"

        await session.execute(
            text(
                """
                INSERT INTO suppliers (
                    id, organization_id, code, legal_name, is_active, created_by, updated_by
                ) VALUES (
                    :id, :organization_id, :code, 'Close-run revision supplier',
                    TRUE, :actor_id, :actor_id
                )
                """
            ),
            {
                "id": supplier_id,
                "organization_id": organization_id,
                "code": f"R{uuid4().hex[:12].upper()}",
                "actor_id": tenant["creator_id"],
            },
        )
        invoice = await SupplierInvoiceService(session).create(
            organization_id,
            tenant["creator_id"],
            SupplierInvoiceCreate(
                supplier_id=supplier_id,
                invoice_number=f"AP-REVISION-{uuid4().hex[:10]}",
                invoice_date=date(2026, 12, 10),
                due_date=date(2026, 12, 25),
                currency_code="XAF",
                subtotal=Decimal("100.00"),
                tax_amount=Decimal("0.00"),
                total_amount=Decimal("100.00"),
            ),
        )

        close_service = FiscalPeriodCloseRunService(session)
        run = await close_service.create(
            organization_id,
            tenant["period_id"],
            tenant["creator_id"],
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )
        assert run.source_revision is not None

        # Description is not part of the close checklist. This mutation must
        # invalidate the run through source_revision even though its digest
        # remains byte-for-byte identical.
        await session.execute(
            text(
                """
                UPDATE supplier_invoices
                   SET description = 'Corrected source description'
                 WHERE organization_id = :org
                   AND id = :invoice_id
                """
            ),
            {"org": organization_id, "invoice_id": invoice.id},
        )
        current_revision = await session.scalar(
            text(
                "SELECT source_revision FROM fiscal_periods "
                "WHERE organization_id = :org AND id = :period"
            ),
            {"org": organization_id, "period": tenant["period_id"]},
        )
        assert current_revision > run.source_revision

        stale_candidate = await close_service.get(
            organization_id, tenant["period_id"], run.id
        )
        assert stale_candidate.current_snapshot_sha256 == run.snapshot_sha256
        assert stale_candidate.is_current is False

        with pytest.raises(HTTPException) as stale_approval:
            await close_service.decide(
                organization_id,
                tenant["period_id"],
                run.id,
                tenant["reviewer_id"],
                FiscalPeriodCloseRunDecision(
                    request_id=uuid4(),
                    approve=True,
                    reason="Reject approval after a source-only change",
                    acknowledge_review_items=True,
                ),
            )
        assert stale_approval.value.status_code == 409
        stale_run = await close_service.get(
            organization_id, tenant["period_id"], run.id
        )
        assert stale_run.status == "STALE"
        assert stale_run.events[-1].event_type == "STALE"

        fresh_run = await close_service.create(
            organization_id,
            tenant["period_id"],
            tenant["creator_id"],
            FiscalPeriodCloseRunCreate(request_id=uuid4()),
        )
        approved = await close_service.decide(
            organization_id,
            tenant["period_id"],
            fresh_run.id,
            tenant["reviewer_id"],
            FiscalPeriodCloseRunDecision(
                request_id=uuid4(),
                approve=True,
                reason="Approve the current source revision",
                acknowledge_review_items=True,
            ),
        )
        assert approved.status == "APPROVED"
        closed = await FiscalPeriodService(session).close_period(
            organization_id, tenant["period_id"], tenant["owner_id"]
        )
        assert closed.status.value == "CLOSED"

        for statement_sql in (
            """
            UPDATE supplier_invoices
               SET description = 'Post-close direct mutation'
             WHERE organization_id = :org AND id = :invoice_id
            """,
            """
            DELETE FROM supplier_invoices
             WHERE organization_id = :org AND id = :invoice_id
            """,
        ):
            with pytest.raises(DBAPIError) as blocked:
                async with session.begin_nested():
                    await session.execute(
                        text(statement_sql),
                        {"org": organization_id, "invoice_id": invoice.id},
                    )
            assert getattr(blocked.value.orig, "sqlstate", None) == "23514"



@pytest.mark.asyncio
async def test_runtime_role_cannot_mutate_or_own_close_run_evidence():
    async with postgres_session() as session:
        if session is None:
            pytest.skip("PostgreSQL integration environment is not configured")

        identity = (
            await session.execute(
                text(
                    """
                    SELECT
                        current_user AS runtime_role,
                        runtime.rolcanlogin,
                        runtime.rolsuper,
                        runtime.rolcreatedb,
                        runtime.rolcreaterole,
                        runtime.rolreplication,
                        runtime.rolbypassrls,
                        pg_get_userbyid(database.datdba) AS database_owner,
                        pg_get_userbyid(schema.nspowner) AS schema_owner,
                        pg_get_userbyid(run_table.relowner) AS run_owner,
                        pg_get_userbyid(event_table.relowner) AS event_owner,
                        pg_has_role(current_user, 'fip_migrator', 'MEMBER')
                            AS can_assume_migration_role,
                        has_database_privilege(current_user, current_database(), 'CREATE')
                            AS can_create_database_objects,
                        has_schema_privilege(current_user, 'public', 'CREATE')
                            AS can_create_schema_objects,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_runs', 'SELECT'
                        ) AS can_read_runs,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_runs', 'INSERT'
                        ) AS can_insert_runs,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_runs', 'UPDATE'
                        ) AS can_update_runs,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_runs', 'DELETE'
                        ) AS can_delete_runs,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_runs', 'TRUNCATE'
                        ) AS can_truncate_runs,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_runs', 'TRIGGER'
                        ) AS can_create_run_triggers,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_runs', 'REFERENCES'
                        ) AS can_reference_runs,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_run_events', 'SELECT'
                        ) AS can_read_events,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_run_events', 'INSERT'
                        ) AS can_insert_events,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_run_events', 'UPDATE'
                        ) AS can_update_events,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_run_events', 'DELETE'
                        ) AS can_delete_events,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_run_events', 'TRUNCATE'
                        ) AS can_truncate_events,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_run_events', 'TRIGGER'
                        ) AS can_create_event_triggers,
                        has_table_privilege(
                            current_user, 'public.fiscal_period_close_run_events', 'REFERENCES'
                        ) AS can_reference_events
                    FROM pg_roles AS runtime
                    CROSS JOIN pg_database AS database
                    CROSS JOIN pg_namespace AS schema
                    CROSS JOIN pg_class AS run_table
                    CROSS JOIN pg_class AS event_table
                    WHERE runtime.rolname = current_user
                      AND database.datname = current_database()
                      AND schema.nspname = 'public'
                      AND run_table.oid = 'public.fiscal_period_close_runs'::regclass
                      AND event_table.oid = 'public.fiscal_period_close_run_events'::regclass
                    """
                )
            )
        ).mappings().one()

        assert identity["runtime_role"] == "fip_user"
        assert identity["rolcanlogin"] is True
        assert identity["rolsuper"] is False
        assert identity["rolcreatedb"] is False
        assert identity["rolcreaterole"] is False
        assert identity["rolreplication"] is False
        assert identity["rolbypassrls"] is False
        assert identity["database_owner"] != "fip_user"
        assert identity["schema_owner"] != "fip_user"
        assert identity["run_owner"] != "fip_user"
        assert identity["event_owner"] != "fip_user"
        assert identity["can_assume_migration_role"] is False
        assert identity["can_create_database_objects"] is False
        assert identity["can_create_schema_objects"] is False
        assert identity["can_read_runs"] is True
        assert identity["can_insert_runs"] is True
        assert identity["can_update_runs"] is False
        assert identity["can_delete_runs"] is False
        assert identity["can_truncate_runs"] is False
        assert identity["can_create_run_triggers"] is False
        assert identity["can_reference_runs"] is False
        assert identity["can_read_events"] is True
        assert identity["can_insert_events"] is True
        assert identity["can_update_events"] is False
        assert identity["can_delete_events"] is False
        assert identity["can_truncate_events"] is False
        assert identity["can_create_event_triggers"] is False
        assert identity["can_reference_events"] is False

        owned_relations = await session.scalar(
            text(
                """
                SELECT count(*)
                  FROM pg_class AS relation
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = relation.relnamespace
                 WHERE left(namespace.nspname, 3) <> 'pg_'
                   AND namespace.nspname <> 'information_schema'
                   AND relation.relowner = (
                       SELECT oid FROM pg_roles WHERE rolname = current_user
                   )
                """
            )
        )
        owned_functions = await session.scalar(
            text(
                """
                SELECT count(*)
                  FROM pg_proc AS procedure
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = procedure.pronamespace
                 WHERE left(namespace.nspname, 3) <> 'pg_'
                   AND namespace.nspname <> 'information_schema'
                   AND procedure.proowner = (
                       SELECT oid FROM pg_roles WHERE rolname = current_user
                   )
                """
            )
        )
        assert owned_relations == 0
        assert owned_functions == 0

        for table_name in (
            "fiscal_period_close_runs",
            "fiscal_period_close_run_events",
        ):
            statements = (
                f"UPDATE public.{table_name} SET updated_at = updated_at WHERE FALSE",
                f"DELETE FROM public.{table_name} WHERE FALSE",
                f"TRUNCATE TABLE public.{table_name}",
                f"ALTER TABLE public.{table_name} DISABLE TRIGGER ALL",
            )
            for statement in statements:
                with pytest.raises(DBAPIError) as denied:
                    async with session.begin_nested():
                        await session.execute(text(statement))
                assert getattr(denied.value.orig, "sqlstate", None) == "42501"
