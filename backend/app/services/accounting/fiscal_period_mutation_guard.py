from __future__ import annotations

from datetime import date
from collections.abc import Iterable

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums.accounting import FiscalPeriodStatus
from app.models.accounting.fiscal_period import FiscalPeriod


async def lock_open_fiscal_periods_for_dates(
    session: AsyncSession,
    organization_id: str,
    dates: Iterable[date],
) -> None:
    """Lock every configured period touched by source-document dates.

    Dates are processed chronologically so a transaction touching more than
    one period acquires period locks in a deterministic order. Dates not
    covered by a configured fiscal period remain outside period-close scope;
    this helper does not silently assign them to a neighbouring period.
    """
    for target_date in sorted(set(dates)):
        # Select the status column rather than the ORM entity. The row lock
        # still serializes writers, while the scalar projection always reads
        # the current database value even if this session already has a stale
        # FiscalPeriod instance in its identity map.
        period_status = await session.scalar(
            select(FiscalPeriod.status)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.start_date <= target_date,
                FiscalPeriod.end_date >= target_date,
            )
            .order_by(FiscalPeriod.start_date, FiscalPeriod.id)
            .limit(1)
            .with_for_update()
        )
        if period_status is None:
            continue
        status_value = getattr(period_status, "value", period_status)
        if status_value != FiscalPeriodStatus.OPEN.value:
            raise HTTPException(
                status_code=409,
                detail="Financial source records can only be changed while their fiscal period is OPEN",
            )
