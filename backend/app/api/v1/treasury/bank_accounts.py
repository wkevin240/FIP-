from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.db.session import get_db
from app.schemas.treasury.bank_account import TreasuryBankAccountCreate, TreasuryBankAccountResponse
from app.services.treasury.treasury_bank_account_service import TreasuryBankAccountService

router = APIRouter()


def get_service(db: AsyncSession = Depends(get_db)) -> TreasuryBankAccountService:
    return TreasuryBankAccountService(db)


@router.post(
    "/",
    response_model=TreasuryBankAccountResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_treasury_bank_account(
    data: TreasuryBankAccountCreate,
    tenant: CurrentTenant = Depends(require_permission("treasury_bank_account:create")),
    service: TreasuryBankAccountService = Depends(get_service),
) -> TreasuryBankAccountResponse:
    return await service.create(tenant.organization_id, tenant.user_id, data)


@router.get("/", response_model=list[TreasuryBankAccountResponse])
async def read_treasury_bank_accounts(
    tenant: CurrentTenant = Depends(require_permission("treasury_bank_account:read")),
    service: TreasuryBankAccountService = Depends(get_service),
) -> list[TreasuryBankAccountResponse]:
    return await service.list(tenant.organization_id)
