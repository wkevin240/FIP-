from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.db.session import get_db
from app.schemas.accounting.organization_settings import (
    FunctionalCurrencyConfigure,
    FunctionalCurrencyResponse,
)
from app.services.accounting.organization_settings_service import OrganizationSettingsService

router = APIRouter()


def get_service(db: AsyncSession = Depends(get_db)) -> OrganizationSettingsService:
    return OrganizationSettingsService(db)


@router.get("/functional-currency", response_model=FunctionalCurrencyResponse)
async def read_functional_currency(
    tenant: CurrentTenant = Depends(require_permission("organization:read_financial_settings")),
    service: OrganizationSettingsService = Depends(get_service),
):
    return await service.get_functional_currency(tenant.organization_id)


@router.put("/functional-currency", response_model=FunctionalCurrencyResponse)
async def configure_functional_currency(
    data: FunctionalCurrencyConfigure,
    tenant: CurrentTenant = Depends(require_permission("organization:configure_financial_settings")),
    service: OrganizationSettingsService = Depends(get_service),
):
    return await service.configure_functional_currency(
        tenant.organization_id,
        tenant.user_id,
        data.currency_code,
    )
