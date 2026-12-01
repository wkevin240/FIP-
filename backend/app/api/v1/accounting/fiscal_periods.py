from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.db.session import get_db
from app.schemas.accounting.fiscal_period import (
    FiscalPeriodCloseChecklistResponse,
    FiscalPeriodCloseReadinessResponse,
    FiscalPeriodCreate,
    FiscalPeriodReopen,
    FiscalPeriodResponse,
)
from app.services.accounting.fiscal_period_service import FiscalPeriodService
from app.schemas.accounting.fiscal_period_close_run import (FiscalPeriodCloseRunCreate, FiscalPeriodCloseRunDecision, FiscalPeriodCloseRunResponse)
from app.services.accounting.fiscal_period_close_run_service import FiscalPeriodCloseRunService

router = APIRouter()


def get_service(db: AsyncSession = Depends(get_db)) -> FiscalPeriodService:
    return FiscalPeriodService(db)


@router.post("/", response_model=FiscalPeriodResponse, status_code=status.HTTP_201_CREATED)
async def create(
    data: FiscalPeriodCreate,
    tenant: CurrentTenant = Depends(require_permission("fiscal_period:create")),
    service: FiscalPeriodService = Depends(get_service),
):
    return await service.create_fiscal_period(tenant.organization_id, data)


@router.get("/by-year/{year_id}", response_model=list[FiscalPeriodResponse])
async def get_by_year(
    year_id: str,
    tenant: CurrentTenant = Depends(require_permission("fiscal_period:read")),
    service: FiscalPeriodService = Depends(get_service),
):
    return await service.get_by_fiscal_year(tenant.organization_id, year_id)


@router.get("/{period_id}/close-readiness", response_model=FiscalPeriodCloseReadinessResponse)
async def close_readiness(
    period_id: str,
    tenant: CurrentTenant = Depends(require_permission("fiscal_period:close")),
    service: FiscalPeriodService = Depends(get_service),
):
    return await service.close_readiness(tenant.organization_id, period_id)


@router.get("/{period_id}/close-checklist", response_model=FiscalPeriodCloseChecklistResponse)
async def close_checklist(
    period_id: str,
    tenant: CurrentTenant = Depends(require_permission("fiscal_period:close")),
    service: FiscalPeriodService = Depends(get_service),
):
    return await service.close_checklist(tenant.organization_id, period_id)


@router.post("/{period_id}/close", response_model=FiscalPeriodResponse)
async def close(
    period_id: str,
    tenant: CurrentTenant = Depends(require_permission("fiscal_period:close")),
    service: FiscalPeriodService = Depends(get_service),
):
    return await service.close_period(tenant.organization_id, period_id, tenant.user_id)


@router.post("/{period_id}/reopen", response_model=FiscalPeriodResponse)
async def reopen(
    period_id: str,
    data: FiscalPeriodReopen,
    tenant: CurrentTenant = Depends(require_permission("fiscal_period:reopen")),
    service: FiscalPeriodService = Depends(get_service),
):
    return await service.reopen_period(tenant.organization_id, period_id, tenant.user_id, data)


def get_close_run_service(db: AsyncSession = Depends(get_db)) -> FiscalPeriodCloseRunService:
    return FiscalPeriodCloseRunService(db)


@router.post(
    "/{period_id}/close-runs",
    response_model=FiscalPeriodCloseRunResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_close_run(
    period_id: str,
    data: FiscalPeriodCloseRunCreate,
    tenant: CurrentTenant = Depends(require_permission("fiscal_period:create_close_run")),
    service: FiscalPeriodCloseRunService = Depends(get_close_run_service),
):
    return await service.create(tenant.organization_id, period_id, tenant.user_id, data)


@router.get(
    "/{period_id}/close-runs/{run_id}",
    response_model=FiscalPeriodCloseRunResponse,
)
async def read_close_run(
    period_id: str,
    run_id: str,
    tenant: CurrentTenant = Depends(require_permission("fiscal_period:read_close_run")),
    service: FiscalPeriodCloseRunService = Depends(get_close_run_service),
):
    return await service.get(tenant.organization_id, period_id, run_id)


@router.post(
    "/{period_id}/close-runs/{run_id}/decision",
    response_model=FiscalPeriodCloseRunResponse,
)
async def decide_close_run(
    period_id: str,
    run_id: str,
    data: FiscalPeriodCloseRunDecision,
    tenant: CurrentTenant = Depends(require_permission("fiscal_period:decide_close_run")),
    service: FiscalPeriodCloseRunService = Depends(get_close_run_service),
):
    return await service.decide(
        tenant.organization_id, period_id, run_id, tenant.user_id, data
    )
