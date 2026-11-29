from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.db.session import get_db
from app.schemas.treasury.customer_receipt_matching import (
    CustomerReceiptBankMatchPreview,
)
from app.services.treasury.customer_receipt_matching_service import (
    CustomerReceiptBankMatchingService,
)

router = APIRouter()


def get_service(
    session: AsyncSession = Depends(get_db),
) -> CustomerReceiptBankMatchingService:
    return CustomerReceiptBankMatchingService(session)


@router.get(
    "/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-receipt-candidates",
    response_model=CustomerReceiptBankMatchPreview,
)
async def preview_customer_receipt_candidates(
    treasury_bank_account_id: str,
    transaction_id: str,
    limit: int = Query(20, ge=1, le=100),
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:read")
    ),
    service: CustomerReceiptBankMatchingService = Depends(get_service),
) -> CustomerReceiptBankMatchPreview:
    return await service.preview(
        tenant.organization_id,
        treasury_bank_account_id,
        transaction_id,
        limit=limit,
    )
