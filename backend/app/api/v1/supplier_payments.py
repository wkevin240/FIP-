from typing import Annotated

from fastapi import APIRouter, Depends, Header, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.db.session import get_db
from app.schemas.supplier_payment import (
    SupplierPaymentAllocationCreate,
    SupplierPaymentAllocationResponse,
    SupplierPaymentCreate,
    SupplierPaymentReconciliationResponse,
    SupplierPaymentResponse,
    SupplierPaymentReverse,
)
from app.services.supplier_payment_service import SupplierPaymentService

router = APIRouter()


async def get_supplier_payment_service(
    session: AsyncSession = Depends(get_db),
) -> SupplierPaymentService:
    return SupplierPaymentService(session)


@router.post("/", response_model=SupplierPaymentResponse, status_code=status.HTTP_201_CREATED)
async def record_supplier_payment(
    payment_in: SupplierPaymentCreate,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    tenant: CurrentTenant = Depends(require_permission("supplier_payment:create")),
    service: SupplierPaymentService = Depends(get_supplier_payment_service),
):
    return await service.record_payment(
        tenant.organization_id, tenant.user_id, payment_in, idempotency_key
    )


@router.get("/{payment_id}", response_model=SupplierPaymentResponse)
async def read_supplier_payment(
    payment_id: str,
    tenant: CurrentTenant = Depends(require_permission("supplier_payment:read")),
    service: SupplierPaymentService = Depends(get_supplier_payment_service),
):
    return await service.get(tenant.organization_id, payment_id)


@router.post(
    "/{payment_id}/allocations",
    response_model=SupplierPaymentAllocationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def allocate_supplier_payment(
    payment_id: str,
    allocation_in: SupplierPaymentAllocationCreate,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    tenant: CurrentTenant = Depends(require_permission("supplier_payment:allocate")),
    service: SupplierPaymentService = Depends(get_supplier_payment_service),
):
    return await service.allocate(
        tenant.organization_id,
        tenant.user_id,
        payment_id,
        allocation_in,
        idempotency_key,
    )


@router.get(
    "/{payment_id}/reconciliation",
    response_model=SupplierPaymentReconciliationResponse,
)
async def read_supplier_payment_reconciliation(
    payment_id: str,
    tenant: CurrentTenant = Depends(require_permission("supplier_payment:read")),
    service: SupplierPaymentService = Depends(get_supplier_payment_service),
):
    return await service.get(tenant.organization_id, payment_id)


@router.post("/{payment_id}/reverse", response_model=SupplierPaymentResponse)
async def reverse_supplier_payment(
    payment_id: str,
    reversal_in: SupplierPaymentReverse,
    tenant: CurrentTenant = Depends(require_permission("supplier_payment:reverse")),
    service: SupplierPaymentService = Depends(get_supplier_payment_service),
):
    return await service.reverse(
        tenant.organization_id, tenant.user_id, payment_id, reversal_in
    )
