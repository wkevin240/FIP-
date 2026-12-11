from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.db.session import get_db
from app.models.supplier_payment import SupplierPaymentMethod
from app.schemas.supplier_payment_ledger_link import (
    SupplierPaymentBankReconciliationLedgerLinkCreate,
    SupplierPaymentBankReconciliationLedgerLinkResponse,
)
from app.schemas.supplier_payment_reconciliation_status import (
    SupplierPaymentReconciliationStatusResponse,
)
from app.schemas.supplier_payment import (
    SupplierPaymentAllocationCreate,
    SupplierPaymentAllocationCreatedResponse,
    SupplierPaymentAllocationResponse,
    SupplierPaymentAllocationPage,
    SupplierPaymentCreate,
    SupplierPaymentBankReconciliationProposalCreate,
    SupplierPaymentBankReconciliationConfirmCreate,
    SupplierPaymentBankReconciliationReasonCreate,
    SupplierPaymentBankReconciliationEventResponse,
    SupplierPaymentReconciliationResponse,
    SupplierPaymentResponse,
    SupplierPaymentReverse,
    SupplierPaymentWorklistResponse,
    SupplierPaymentWorklistStatus,
)
from app.services.supplier_payment_bank_matching_service import (
    SupplierPaymentBankMatchingService,
)
from app.services.supplier_payment_service import SupplierPaymentService
from app.services.supplier_payment_reconciliation_service import (
    SupplierPaymentReconciliationService,
)
from app.services.supplier_payment_ledger_link_service import SupplierPaymentLedgerLinkService
from app.services.supplier_payment_reconciliation_status_service import (
    SupplierPaymentReconciliationStatusService,
)

router = APIRouter()


async def get_supplier_payment_service(
    session: AsyncSession = Depends(get_db),
) -> SupplierPaymentService:
    return SupplierPaymentService(session)


async def get_supplier_payment_bank_matching_service(
    session: AsyncSession = Depends(get_db),
) -> SupplierPaymentBankMatchingService:
    return SupplierPaymentBankMatchingService(session)


async def get_supplier_payment_reconciliation_service(
    session: AsyncSession = Depends(get_db),
) -> SupplierPaymentReconciliationService:
    return SupplierPaymentReconciliationService(session)


async def get_supplier_payment_ledger_link_service(
    session: AsyncSession = Depends(get_db),
) -> SupplierPaymentLedgerLinkService:
    return SupplierPaymentLedgerLinkService(session)


def get_supplier_payment_reconciliation_status_service(
    session: AsyncSession = Depends(get_db),
) -> SupplierPaymentReconciliationStatusService:
    return SupplierPaymentReconciliationStatusService(session)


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


@router.get("/", response_model=SupplierPaymentWorklistResponse)
async def list_supplier_payments(
    supplier_id: str | None = Query(default=None, min_length=1, max_length=128),
    status_filter: SupplierPaymentWorklistStatus | None = Query(default=None, alias="status"),
    payment_method: SupplierPaymentMethod | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=512),
    tenant: CurrentTenant = Depends(require_permission("supplier_payment:read")),
    service: SupplierPaymentService = Depends(get_supplier_payment_service),
):
    return await service.list_payments(
        tenant.organization_id,
        supplier_id=supplier_id,
        status_filter=status_filter,
        payment_method=payment_method,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        cursor=cursor,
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
    response_model=SupplierPaymentAllocationCreatedResponse,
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
    "/{payment_id}/allocations",
    response_model=SupplierPaymentAllocationPage,
)
async def list_supplier_payment_allocations(
    payment_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = Query(default=None, max_length=1024),
    tenant: CurrentTenant = Depends(require_permission("supplier_payment:read")),
    service: SupplierPaymentService = Depends(get_supplier_payment_service),
):
    return await service.list_allocations(
        tenant.organization_id, payment_id, limit=limit, cursor=cursor
    )


@router.get(
    "/{payment_id}/reconciliation",
    response_model=SupplierPaymentReconciliationResponse,
)
async def read_supplier_payment_reconciliation(
    payment_id: str,
    limit: int = Query(default=20, ge=1, le=100),
    tenant: CurrentTenant = Depends(require_permission("supplier_payment:read")),
    service: SupplierPaymentBankMatchingService = Depends(
        get_supplier_payment_bank_matching_service
    ),
):
    return await service.preview(tenant.organization_id, payment_id, limit=limit)


@router.post("/{payment_id}/reverse", response_model=SupplierPaymentResponse)
async def reverse_supplier_payment(
    payment_id: str,
    reversal_in: SupplierPaymentReverse,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    tenant: CurrentTenant = Depends(require_permission("supplier_payment:reverse")),
    service: SupplierPaymentService = Depends(get_supplier_payment_service),
):
    return await service.reverse(
        tenant.organization_id,
        tenant.user_id,
        payment_id,
        reversal_in,
        idempotency_key,
    )



@router.post(
    "/{payment_id}/reconciliation/proposals",
    response_model=SupplierPaymentBankReconciliationEventResponse,
    status_code=status.HTTP_201_CREATED,
)
async def propose_supplier_payment_bank_reconciliation(
    payment_id: str,
    payload: SupplierPaymentBankReconciliationProposalCreate,
    tenant: CurrentTenant = Depends(
        require_permission("supplier_payment_reconciliation:propose")
    ),
    service: SupplierPaymentReconciliationService = Depends(
        get_supplier_payment_reconciliation_service
    ),
):
    return await service.propose(
        tenant.organization_id,
        tenant.user_id,
        payment_id,
        payload.bank_transaction_id,
        payload.idempotency_key,
    )


@router.post(
    "/{payment_id}/reconciliation/transactions/{bank_transaction_id}/proposals/{proposal_id}/confirm",
    response_model=SupplierPaymentBankReconciliationEventResponse,
)
async def confirm_supplier_payment_bank_reconciliation(
    payment_id: str,
    bank_transaction_id: str,
    proposal_id: str,
    payload: SupplierPaymentBankReconciliationConfirmCreate,
    tenant: CurrentTenant = Depends(
        require_permission("supplier_payment_reconciliation:decide")
    ),
    service: SupplierPaymentReconciliationService = Depends(
        get_supplier_payment_reconciliation_service
    ),
):
    return await service.confirm(
        tenant.organization_id,
        tenant.user_id,
        payment_id,
        bank_transaction_id,
        proposal_id,
        payload.idempotency_key,
    )


@router.post(
    "/{payment_id}/reconciliation/transactions/{bank_transaction_id}/proposals/{proposal_id}/reject",
    response_model=SupplierPaymentBankReconciliationEventResponse,
)
async def reject_supplier_payment_bank_reconciliation(
    payment_id: str,
    bank_transaction_id: str,
    proposal_id: str,
    payload: SupplierPaymentBankReconciliationReasonCreate,
    tenant: CurrentTenant = Depends(
        require_permission("supplier_payment_reconciliation:decide")
    ),
    service: SupplierPaymentReconciliationService = Depends(
        get_supplier_payment_reconciliation_service
    ),
):
    return await service.reject(
        tenant.organization_id,
        tenant.user_id,
        payment_id,
        bank_transaction_id,
        proposal_id,
        payload.idempotency_key,
        payload.reason,
    )


@router.post(
    "/{payment_id}/reconciliation/transactions/{bank_transaction_id}/confirmations/{confirmation_event_id}/reversal",
    response_model=SupplierPaymentBankReconciliationEventResponse,
)
async def reverse_supplier_payment_bank_reconciliation(
    payment_id: str,
    bank_transaction_id: str,
    confirmation_event_id: str,
    payload: SupplierPaymentBankReconciliationReasonCreate,
    tenant: CurrentTenant = Depends(
        require_permission("supplier_payment_reconciliation:reverse")
    ),
    service: SupplierPaymentReconciliationService = Depends(
        get_supplier_payment_reconciliation_service
    ),
):
    return await service.reverse(
        tenant.organization_id,
        tenant.user_id,
        payment_id,
        bank_transaction_id,
        confirmation_event_id,
        payload.idempotency_key,
        payload.reason,
    )


@router.get(
    "/{payment_id}/reconciliation/events",
    response_model=list[SupplierPaymentBankReconciliationEventResponse],
)
async def read_supplier_payment_bank_reconciliation_history(
    payment_id: str,
    tenant: CurrentTenant = Depends(
        require_permission("supplier_payment_reconciliation:read")
    ),
    service: SupplierPaymentReconciliationService = Depends(
        get_supplier_payment_reconciliation_service
    ),
):
    return await service.history(tenant.organization_id, payment_id)


@router.get(
    "/{payment_id}/reconciliation/status",
    response_model=SupplierPaymentReconciliationStatusResponse,
)
async def read_supplier_payment_reconciliation_status(
    payment_id: str,
    tenant: CurrentTenant = Depends(
        require_permission("supplier_payment_reconciliation:read")
    ),
    service: SupplierPaymentReconciliationStatusService = Depends(
        get_supplier_payment_reconciliation_status_service
    ),
):
    return await service.get_status(tenant.organization_id, payment_id)


@router.post(
    "/{payment_id}/reconciliation/transactions/{bank_transaction_id}/confirmations/{confirmation_event_id}/ledger-links",
    response_model=SupplierPaymentBankReconciliationLedgerLinkResponse,
    status_code=status.HTTP_201_CREATED,
)
async def link_supplier_payment_reconciliation_to_posted_entry(
    payment_id: str,
    bank_transaction_id: str,
    confirmation_event_id: str,
    payload: SupplierPaymentBankReconciliationLedgerLinkCreate,
    tenant: CurrentTenant = Depends(
        require_permission("supplier_payment_reconciliation:link_ledger")
    ),
    service: SupplierPaymentLedgerLinkService = Depends(get_supplier_payment_ledger_link_service),
):
    return await service.link_posted_entry(
        tenant.organization_id,
        tenant.user_id,
        payment_id,
        bank_transaction_id,
        confirmation_event_id,
        payload.journal_entry_id,
        payload.idempotency_key,
    )


@router.get(
    "/{payment_id}/reconciliation/transactions/{bank_transaction_id}/confirmations/{confirmation_event_id}/ledger-links",
    response_model=list[SupplierPaymentBankReconciliationLedgerLinkResponse],
)
async def read_supplier_payment_reconciliation_ledger_links(
    payment_id: str,
    bank_transaction_id: str,
    confirmation_event_id: str,
    tenant: CurrentTenant = Depends(
        require_permission("supplier_payment_reconciliation:read")
    ),
    service: SupplierPaymentLedgerLinkService = Depends(get_supplier_payment_ledger_link_service),
):
    return await service.list_links(
        tenant.organization_id,
        payment_id,
        bank_transaction_id,
        confirmation_event_id,
    )
