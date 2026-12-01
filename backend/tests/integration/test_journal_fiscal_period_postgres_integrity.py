"""PostgreSQL contract for journal writes into closed fiscal periods."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.schemas.accounting.fiscal_period_close_run import (
    FiscalPeriodCloseRunCreate,
    FiscalPeriodCloseRunDecision,
)
from app.services.accounting.fiscal_period_close_run_service import (
    FiscalPeriodCloseRunService,
)
from app.services.accounting.fiscal_period_service import FiscalPeriodService


@pytest.mark.asyncio
async def test_journal_entries_cannot_bypass_closed_fiscal_periods() -> None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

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
                    suffix = uuid4().hex
                    organization_id = f"period-guard-org-{suffix}"
                    creator_id = f"period-guard-creator-{suffix}"
                    reviewer_id = f"period-guard-manager-{suffix}"
                    owner_id = f"period-guard-owner-{suffix}"
                    fiscal_year_id = f"period-guard-year-{suffix}"
                    close_period_id = f"period-guard-close-{suffix}"
                    entry_period_id = f"period-guard-entry-{suffix}"
                    entry_id = f"period-guard-entry-row-{suffix}"

                    await session.execute(
                        text(
                            """
                            INSERT INTO organizations (id, name, is_active, created_at, updated_at)
                            VALUES (:id, 'integration-only', TRUE, NOW(), NOW())
                            """
                        ),
                        {"id": organization_id},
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
                                    id, email, full_name, hashed_password,
                                    is_active, is_superuser, created_at, updated_at
                                ) VALUES (
                                    :id, :email, :full_name, 'integration-only',
                                    TRUE, FALSE, NOW(), NOW()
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
                                    id, user_id, organization_id, role, is_active,
                                    created_at, updated_at
                                ) VALUES (:id, :user_id, :org, :role, TRUE, NOW(), NOW())
                                """
                            ),
                            {
                                "id": f"membership-{user_id}",
                                "user_id": user_id,
                                "org": organization_id,
                                "role": role,
                            },
                        )

                    await session.execute(
                        text(
                            """
                            INSERT INTO fiscal_years (
                                id, name, start_date, end_date, organization_id,
                                status, created_at, updated_at
                            ) VALUES (
                                :id, '2026', DATE '2026-01-01', DATE '2026-12-31',
                                :org, 'OPEN', NOW(), NOW()
                            )
                            """
                        ),
                        {"id": fiscal_year_id, "org": organization_id},
                    )
                    await session.execute(
                        text(
                            """
                            INSERT INTO fiscal_periods (
                                id, name, start_date, end_date, status,
                                fiscal_year_id, organization_id, created_at, updated_at
                            ) VALUES
                                (
                                    :close_id, 'January 2026', DATE '2026-01-01',
                                    DATE '2026-01-31', 'OPEN', :year_id, :org, NOW(), NOW()
                                ),
                                (
                                    :entry_period_id, 'February 2026', DATE '2026-02-01',
                                    DATE '2026-02-28', 'OPEN', :year_id, :org, NOW(), NOW()
                                )
                            """
                        ),
                        {
                            "close_id": close_period_id,
                            "entry_period_id": entry_period_id,
                            "year_id": fiscal_year_id,
                            "org": organization_id,
                        },
                    )

                    definition = await session.scalar(
                        text(
                            """
                            SELECT pg_get_triggerdef(oid)
                              FROM pg_trigger
                             WHERE tgrelid = 'journal_entries'::regclass
                               AND tgname = 'trg_journal_entries_require_open_period'
                               AND NOT tgisinternal
                            """
                        )
                    )
                    assert definition is not None
                    assert "BEFORE" in definition
                    assert "INSERT OR UPDATE OF fiscal_period_id, organization_id, status" in definition
                    assert "fip_journal_entry_require_open_period" in definition

                    await session.execute(
                        text(
                            """
                            INSERT INTO journal_entries (
                                id, organization_id, fiscal_period_id, entry_date,
                                description, status, idempotency_key, idempotency_hash,
                                created_by, created_at, updated_at
                            ) VALUES (
                                :id, :org, :period_id, DATE '2026-02-10',
                                'integration-only', 'DRAFT', :key, repeat('b', 64),
                                :creator, NOW(), NOW()
                            )
                            """
                        ),
                        {
                            "id": entry_id,
                            "org": organization_id,
                            "period_id": entry_period_id,
                            "key": f"period-guard-entry-key-{suffix}",
                            "creator": creator_id,
                        },
                    )

                    close_service = FiscalPeriodCloseRunService(session)
                    run = await close_service.create(
                        organization_id,
                        close_period_id,
                        creator_id,
                        FiscalPeriodCloseRunCreate(request_id=uuid4()),
                    )
                    approved = await close_service.decide(
                        organization_id,
                        close_period_id,
                        run.id,
                        reviewer_id,
                        FiscalPeriodCloseRunDecision(
                            request_id=uuid4(),
                            approve=True,
                            reason="Independent approval for the journal period-guard contract",
                        ),
                    )
                    assert approved.status == "APPROVED"
                    closed = await FiscalPeriodService(session).close_period(
                        organization_id, close_period_id, owner_id
                    )
                    assert closed.status.value == "CLOSED"

                    with pytest.raises(DBAPIError) as insert_error:
                        async with session.begin_nested():
                            await session.execute(
                                text(
                                    """
                                    INSERT INTO journal_entries (
                                        id, organization_id, fiscal_period_id, entry_date,
                                        description, status, idempotency_key, idempotency_hash,
                                        created_by, created_at, updated_at
                                    ) VALUES (
                                        :id, :org, :period_id, DATE '2026-01-10',
                                        'integration-only', 'DRAFT', :key, repeat('a', 64),
                                        :creator, NOW(), NOW()
                                    )
                                    """
                                ),
                                {
                                    "id": f"period-guard-closed-insert-{suffix}",
                                    "org": organization_id,
                                    "period_id": close_period_id,
                                    "key": f"period-guard-closed-insert-key-{suffix}",
                                    "creator": creator_id,
                                },
                            )
                    assert getattr(insert_error.value.orig, "sqlstate", None) == "23514"

                    with pytest.raises(DBAPIError) as post_error:
                        async with session.begin_nested():
                            await session.execute(
                                text(
                                    """
                                    UPDATE journal_entries
                                       SET fiscal_period_id = :closed_period,
                                           status = 'POSTED'
                                     WHERE organization_id = :org AND id = :entry_id
                                    """
                                ),
                                {
                                    "closed_period": close_period_id,
                                    "org": organization_id,
                                    "entry_id": entry_id,
                                },
                            )
                    assert getattr(post_error.value.orig, "sqlstate", None) == "23514"

                    row = (
                        await session.execute(
                            text(
                                """
                                SELECT fiscal_period_id, status::text
                                  FROM journal_entries
                                 WHERE organization_id = :org AND id = :entry_id
                                """
                            ),
                            {"org": organization_id, "entry_id": entry_id},
                        )
                    ).one()
                    assert row.fiscal_period_id == entry_period_id
                    assert row.status == "DRAFT"
            finally:
                if outer_transaction.is_active:
                    await outer_transaction.rollback()
    finally:
        await engine.dispose()
