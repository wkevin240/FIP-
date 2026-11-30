from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.core.validation import validate_pagination
from app.db.session import get_db
from app.schemas.invoicing.customer_receipt import (
    CustomerReceiptAllocationCreate,
    CustomerReceiptAllocationResponse,
    CustomerReceiptAllocationReversalCreate,
    CustomerReceiptAllocationReversalResponse,
    CustomerReceiptCreate,
    CustomerReceiptDetailResponse,
    CustomerReceiptResponse,
)
from app.services.invoicing.customer_receipt_service import CustomerReceiptService

router = APIRouter()


def get_customer_receipt_service(db: AsyncSession = Depends(get_db)) -> CustomerReceiptService:
    return CustomerReceiptService(db)


@router.post("/", response_model=CustomerReceiptResponse, status_code=status.HTTP_201_CREATED)
async def create_customer_receipt(
    receipt_in: CustomerReceiptCreate,
    tenant: CurrentTenant = Depends(require_permission("customer_receipt:create")),
    service: CustomerReceiptService = Depends(get_customer_receipt_service),
):
    return await service.create(tenant.organization_id, tenant.user_id, receipt_in)


@router.get("/", response_model=list[CustomerReceiptResponse])
async def read_customer_receipts(
    skip: int = 0,
    limit: int = 100,
    customer_id: str | None = None,
    tenant: CurrentTenant = Depends(require_permission("customer_receipt:read")),
    service: CustomerReceiptService = Depends(get_customer_receipt_service),
):
    skip, limit = validate_pagination(skip, limit)
    return await service.list(
        tenant.organization_id,
        skip=skip,
        limit=limit,
        customer_id=customer_id,
    )


@router.get("/{receipt_id}", response_model=CustomerReceiptDetailResponse)
async def read_customer_receipt(
    receipt_id: str,
    tenant: CurrentTenant = Depends(require_permission("customer_receipt:read")),
    service: CustomerReceiptService = Depends(get_customer_receipt_service),
):
    return await service.get(tenant.organization_id, receipt_id)


@router.post(
    "/{receipt_id}/allocations",
    response_model=CustomerReceiptAllocationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def allocate_customer_receipt(
    receipt_id: str,
    allocation_in: CustomerReceiptAllocationCreate,
    tenant: CurrentTenant = Depends(require_permission("customer_receipt:allocate")),
    service: CustomerReceiptService = Depends(get_customer_receipt_service),
):
    return await service.allocate(
        tenant.organization_id,
        tenant.user_id,
        receipt_id,
        allocation_in,
    )


@router.post(
    "/{receipt_id}/allocations/{allocation_id}/reversal",
    response_model=CustomerReceiptAllocationReversalResponse,
    status_code=status.HTTP_201_CREATED,
)
async def reverse_customer_receipt_allocation(
    receipt_id: str,
    allocation_id: str,
    reversal_in: CustomerReceiptAllocationReversalCreate,
    tenant: CurrentTenant = Depends(require_permission("customer_receipt:reverse_allocation")),
    service: CustomerReceiptService = Depends(get_customer_receipt_service),
):
    return await service.reverse_allocation(
        tenant.organization_id,
        tenant.user_id,
        receipt_id,
        allocation_id,
        reversal_in,
    )
