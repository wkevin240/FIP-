"""PostgreSQL contract for persisted period-close snapshots and independent sign-off."""

import os
from contextlib import asynccontextmanager
from datetime import date
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.schemas.accounting.fiscal_period_close_run import (
    FiscalPeriodCloseRunCreate,
    FiscalPeriodCloseRunDecision,
)
from app.services.accounting.fiscal_period_close_run_service import (
    FiscalPeriodCloseRunService,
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


async def create_tenant(session: AsyncSession) -> dict[str, str]:
    suffix = uuid4().hex
    organization_id = f"close-run-org-{suffix}"
    creator_id = f"close-run-accountant-{suffix}"
    reviewer_id = f"close-run-manager-{suffix}"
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
    for user_id, role in ((creator_id, "ACCOUNTANT"), (reviewer_id, "MANAGER")):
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
        "period_id": period_id,
    }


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
