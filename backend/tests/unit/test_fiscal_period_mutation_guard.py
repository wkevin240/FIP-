from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.core.enums.accounting import FiscalPeriodStatus
from app.services.accounting.fiscal_period_mutation_guard import (
    lock_open_fiscal_periods_for_dates,
)


@pytest.mark.asyncio
async def test_period_guard_deduplicates_dates_and_locks_in_chronological_order():
    session = SimpleNamespace(
        scalar=AsyncMock(
            side_effect=[
                SimpleNamespace(id="period-nov", status=FiscalPeriodStatus.OPEN),
                SimpleNamespace(id="period-dec", status=FiscalPeriodStatus.OPEN),
            ]
        )
    )

    await lock_open_fiscal_periods_for_dates(
        session,
        "org-1",
        [
            date(2026, 12, 15),
            date(2026, 11, 15),
            date(2026, 12, 15),
        ],
    )

    assert session.scalar.await_count == 2


@pytest.mark.asyncio
async def test_period_guard_rejects_a_closed_period():
    session = SimpleNamespace(
        scalar=AsyncMock(
            return_value=SimpleNamespace(id="period-closed", status=FiscalPeriodStatus.CLOSED)
        )
    )

    with pytest.raises(HTTPException) as error:
        await lock_open_fiscal_periods_for_dates(
            session, "org-1", [date(2026, 12, 15)]
        )

    assert error.value.status_code == 409
    assert "OPEN" in error.value.detail


@pytest.mark.asyncio
async def test_period_guard_allows_dates_not_covered_by_a_configured_period():
    session = SimpleNamespace(scalar=AsyncMock(return_value=None))

    await lock_open_fiscal_periods_for_dates(
        session, "org-1", [date(2026, 12, 15)]
    )

    session.scalar.assert_awaited_once()
