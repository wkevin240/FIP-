from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.db.session import get_db
from app.schemas.treasury.statement_balance_position import (
    TreasuryStatementBalancePositionResponse,
)
from app.services.treasury.statement_balance_position_service import (
    TreasuryStatementBalancePositionService,
)

router = APIRouter()


def get_service(
    db: AsyncSession = Depends(get_db),
) -> TreasuryStatementBalancePositionService:
    return TreasuryStatementBalancePositionService(db)


@router.get(
    "/statement-balances",
    response_model=TreasuryStatementBalancePositionResponse,
)
async def read_statement_balance_position(
    tenant: CurrentTenant = Depends(require_permission("bank_statement:read")),
    service: TreasuryStatementBalancePositionService = Depends(get_service),
) -> TreasuryStatementBalancePositionResponse:
    return await service.get_position(tenant.organization_id)
