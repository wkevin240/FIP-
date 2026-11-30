from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Header, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.core.validation import validate_pagination
from app.db.session import get_db
from app.schemas.supplier_invoice import SupplierInvoiceCreate, SupplierInvoiceResponse, SupplierInvoiceUpdate
from app.schemas.supplier_invoice_aging import SupplierApprovedExposureAgingResponse
from app.schemas.supplier_invoice_accounting_coding import (
    SupplierInvoiceAccountingCodingCreate,
    SupplierInvoiceAccountingCodingDecision,
    SupplierInvoiceAccountingCodingResponse,
)
from app.schemas.supplier_invoice_journal_draft import (
    SupplierInvoiceJournalDraftCreate,
    SupplierInvoiceJournalDraftResponse,
    SupplierInvoiceJournalDraftVoidDecision,
    SupplierInvoiceJournalDraftVoidEventResponse,
    SupplierInvoiceJournalDraftVoidLifecycleResponse,
    SupplierInvoiceJournalDraftVoidRequest,
)
from app.services.supplier_invoice_service import SupplierInvoiceService
from app.services.supplier_invoice_accounting_coding_service import SupplierInvoiceAccountingCodingService
from app.services.supplier_invoice_journal_draft_service import SupplierInvoiceJournalDraftService

router = APIRouter()


def get_supplier_invoice_service(db: AsyncSession = Depends(get_db)) -> SupplierInvoiceService:
    return SupplierInvoiceService(db)


def get_supplier_invoice_accounting_coding_service(
    db: AsyncSession = Depends(get_db),
) -> SupplierInvoiceAccountingCodingService:
    return SupplierInvoiceAccountingCodingService(db)


def get_supplier_invoice_journal_draft_service(
    db: AsyncSession = Depends(get_db),
) -> SupplierInvoiceJournalDraftService:
    return SupplierInvoiceJournalDraftService(db)


@router.post("/", response_model=SupplierInvoiceResponse, status_code=status.HTTP_201_CREATED)
async def create_supplier_invoice(
    invoice_in: SupplierInvoiceCreate,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:create")),
    service: SupplierInvoiceService = Depends(get_supplier_invoice_service),
):
    return await service.create(tenant.organization_id, tenant.user_id, invoice_in)


@router.get("/aging", response_model=SupplierApprovedExposureAgingResponse)
async def read_supplier_invoice_aging(
    as_of_date: date,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:read")),
    service: SupplierInvoiceService = Depends(get_supplier_invoice_service),
):
    return {
        "as_of_date": as_of_date,
        "rows": await service.approved_exposure_aging(tenant.organization_id, as_of_date),
    }


@router.get("/", response_model=list[SupplierInvoiceResponse])
async def read_supplier_invoices(
    skip: int = 0,
    limit: int = 100,
    status_value: str | None = None,
    supplier_id: str | None = None,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:read")),
    service: SupplierInvoiceService = Depends(get_supplier_invoice_service),
):
    skip, limit = validate_pagination(skip, limit)
    return await service.list(
        tenant.organization_id,
        skip=skip,
        limit=limit,
        status_value=status_value,
        supplier_id=supplier_id,
    )


@router.post(
    "/{invoice_id}/accounting-coding",
    response_model=SupplierInvoiceAccountingCodingResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_supplier_invoice_accounting_coding(
    invoice_id: str,
    data: SupplierInvoiceAccountingCodingCreate,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=1, max_length=128)
    ],
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:code_accounting")),
    service: SupplierInvoiceAccountingCodingService = Depends(get_supplier_invoice_accounting_coding_service),
):
    return await service.create_coding(
        tenant.organization_id,
        tenant.user_id,
        invoice_id,
        idempotency_key,
        data,
    )


@router.get(
    "/{invoice_id}/accounting-coding",
    response_model=SupplierInvoiceAccountingCodingResponse,
)
async def read_supplier_invoice_accounting_coding(
    invoice_id: str,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:read_accounting_coding")),
    service: SupplierInvoiceAccountingCodingService = Depends(get_supplier_invoice_accounting_coding_service),
):
    return await service.get_latest(tenant.organization_id, invoice_id)


@router.post(
    "/{invoice_id}/accounting-coding/{coding_id}/approve",
    response_model=SupplierInvoiceAccountingCodingResponse,
)
async def approve_supplier_invoice_accounting_coding(
    invoice_id: str,
    coding_id: str,
    data: SupplierInvoiceAccountingCodingDecision,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:decide_accounting_coding")),
    service: SupplierInvoiceAccountingCodingService = Depends(get_supplier_invoice_accounting_coding_service),
):
    return await service.decide_coding(
        tenant.organization_id,
        tenant.user_id,
        invoice_id,
        coding_id,
        approve=True,
        reason=data.reason,
    )


@router.post(
    "/{invoice_id}/accounting-coding/{coding_id}/reject",
    response_model=SupplierInvoiceAccountingCodingResponse,
)
async def reject_supplier_invoice_accounting_coding(
    invoice_id: str,
    coding_id: str,
    data: SupplierInvoiceAccountingCodingDecision,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:decide_accounting_coding")),
    service: SupplierInvoiceAccountingCodingService = Depends(get_supplier_invoice_accounting_coding_service),
):
    return await service.decide_coding(
        tenant.organization_id,
        tenant.user_id,
        invoice_id,
        coding_id,
        approve=False,
        reason=data.reason,
    )


@router.post(
    "/{invoice_id}/accounting-journal-draft",
    response_model=SupplierInvoiceJournalDraftResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_supplier_invoice_journal_draft(
    invoice_id: str,
    data: SupplierInvoiceJournalDraftCreate,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=1, max_length=128)
    ],
    tenant: CurrentTenant = Depends(require_permission("journal_entry:create")),
    service: SupplierInvoiceJournalDraftService = Depends(get_supplier_invoice_journal_draft_service),
):
    return await service.create_draft(
        tenant.organization_id,
        tenant.user_id,
        invoice_id,
        idempotency_key,
        data,
    )


@router.get(
    "/{invoice_id}/accounting-journal-draft",
    response_model=SupplierInvoiceJournalDraftResponse,
)
async def read_supplier_invoice_journal_draft(
    invoice_id: str,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:read")),
    service: SupplierInvoiceJournalDraftService = Depends(get_supplier_invoice_journal_draft_service),
):
    return await service.get_latest(tenant.organization_id, invoice_id)


@router.post(
    "/{invoice_id}/accounting-journal-draft/{draft_id}/void-request",
    response_model=SupplierInvoiceJournalDraftVoidEventResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_supplier_invoice_journal_draft_void(
    invoice_id: str,
    draft_id: str,
    data: SupplierInvoiceJournalDraftVoidRequest,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:request_journal_draft_void")),
    service: SupplierInvoiceJournalDraftService = Depends(get_supplier_invoice_journal_draft_service),
):
    return await service.request_void(
        tenant.organization_id, tenant.user_id, invoice_id, draft_id, data.reason
    )


@router.post(
    "/{invoice_id}/accounting-journal-draft/{draft_id}/void-decision",
    response_model=SupplierInvoiceJournalDraftVoidEventResponse,
)
async def decide_supplier_invoice_journal_draft_void(
    invoice_id: str,
    draft_id: str,
    data: SupplierInvoiceJournalDraftVoidDecision,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:decide_journal_draft_void")),
    service: SupplierInvoiceJournalDraftService = Depends(get_supplier_invoice_journal_draft_service),
):
    return await service.decide_void(
        tenant.organization_id, tenant.user_id, invoice_id, draft_id, data.approve, data.reason
    )


@router.get(
    "/{invoice_id}/accounting-journal-draft/{draft_id}/void-lifecycle",
    response_model=SupplierInvoiceJournalDraftVoidLifecycleResponse,
)
async def read_supplier_invoice_journal_draft_void_lifecycle(
    invoice_id: str,
    draft_id: str,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:read")),
    service: SupplierInvoiceJournalDraftService = Depends(get_supplier_invoice_journal_draft_service),
):
    return await service.get_void_lifecycle(tenant.organization_id, invoice_id, draft_id)


@router.get("/{invoice_id}", response_model=SupplierInvoiceResponse)
async def read_supplier_invoice(
    invoice_id: str,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:read")),
    service: SupplierInvoiceService = Depends(get_supplier_invoice_service),
):
    return await service.get(tenant.organization_id, invoice_id)


@router.patch("/{invoice_id}", response_model=SupplierInvoiceResponse)
async def update_supplier_invoice(
    invoice_id: str,
    invoice_in: SupplierInvoiceUpdate,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:update")),
    service: SupplierInvoiceService = Depends(get_supplier_invoice_service),
):
    return await service.update(tenant.organization_id, invoice_id, tenant.user_id, invoice_in)


@router.post("/{invoice_id}/approve", response_model=SupplierInvoiceResponse)
async def approve_supplier_invoice(
    invoice_id: str,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:approve")),
    service: SupplierInvoiceService = Depends(get_supplier_invoice_service),
):
    return await service.approve(tenant.organization_id, invoice_id, tenant.user_id)


@router.post("/{invoice_id}/cancel", response_model=SupplierInvoiceResponse)
async def cancel_supplier_invoice(
    invoice_id: str,
    tenant: CurrentTenant = Depends(require_permission("supplier_invoice:cancel")),
    service: SupplierInvoiceService = Depends(get_supplier_invoice_service),
):
    return await service.cancel(tenant.organization_id, invoice_id, tenant.user_id)
