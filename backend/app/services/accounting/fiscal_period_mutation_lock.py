from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums.accounting import FiscalPeriodStatus
from app.models.accounting.fiscal_period import FiscalPeriod


async def lock_open_fiscal_periods_for_dates(
    session: AsyncSession,
    organization_id: str,
    source_dates: Iterable[date],
) -> list[FiscalPeriod]:
    """Lock all tenant periods touched by source dates in stable ID order.

    Dates outside configured periods are outside the period-close checklist
    contract and do not acquire a period lock. PostgreSQL row locks serialize
    matching writes with close-run approval and final period closure.
    """
    dates = sorted({value for value in source_dates if value is not None})
    if not dates:
        return []

    date_predicates = [
        and_(FiscalPeriod.start_date <= value, FiscalPeriod.end_date >= value)
        for value in dates
    ]
    periods = list(
        (
            await session.scalars(
                select(FiscalPeriod)
                .where(
                    FiscalPeriod.organization_id == organization_id,
                    or_(*date_predicates),
                )
                .order_by(FiscalPeriod.id)
                .with_for_update()
            )
        ).all()
    )
    closed = [period.id for period in periods if period.status != FiscalPeriodStatus.OPEN]
    if closed:
        raise HTTPException(
            status_code=409,
            detail=(
                "Financial source mutations are blocked for non-open fiscal "
                f"periods: {', '.join(closed)}"
            ),
        )
    return periods
