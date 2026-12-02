from datetime import date

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.core.validation import validate_pagination
from app.db.session import get_db
from app.models.customer_invoice import CustomerInvoiceStatus
from app.schemas.accounting.journal_entry import JournalEntryResponse
from app.schemas.invoicing.customer_invoice_aging import CustomerReceivableAgingResponse
from app.schemas.invoicing.customer_invoice import (
    CustomerInvoiceAccountingEntryCreate,
    CustomerInvoiceAccountingEntryVoidDecision,
    CustomerInvoiceAccountingEntryVoidEventResponse,
    CustomerInvoiceAccountingEntryVoidLifecycleResponse,
    CustomerInvoiceAccountingEntryVoidRequest,
    CustomerInvoiceCreate,
    CustomerInvoiceResponse,
    CustomerInvoiceUpdate,
)
from app.services.invoicing.customer_invoice_service import CustomerInvoiceService

router = APIRouter()


def get_customer_invoice_service(db: AsyncSession = Depends(get_db)) -> CustomerInvoiceService:
    return CustomerInvoiceService(db)


@router.get("/aging", response_model=CustomerReceivableAgingResponse)
async def read_customer_receivable_aging(
    as_of_date: date,
    tenant: CurrentTenant = Depends(require_permission("customer_invoice:read")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    return {
        "as_of_date": as_of_date,
        "rows": await service.approved_exposure_aging(tenant.organization_id, as_of_date),
    }


@router.post("/", response_model=CustomerInvoiceResponse, status_code=status.HTTP_201_CREATED)
async def create_customer_invoice(
    invoice_in: CustomerInvoiceCreate,
    tenant: CurrentTenant = Depends(require_permission("customer_invoice:create")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    return await service.create(tenant.organization_id, tenant.user_id, invoice_in)


@router.get("/", response_model=list[CustomerInvoiceResponse])
async def read_customer_invoices(
    skip: int = 0,
    limit: int = 100,
    customer_id: str | None = None,
    invoice_status: CustomerInvoiceStatus | None = None,
    due_before: date | None = None,
    tenant: CurrentTenant = Depends(require_permission("customer_invoice:read")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    skip, limit = validate_pagination(skip, limit)
    return await service.list_with_balance(
        tenant.organization_id,
        skip=skip,
        limit=limit,
        customer_id=customer_id,
        invoice_status=invoice_status,
        due_before=due_before,
    )


@router.get("/{invoice_id}", response_model=CustomerInvoiceResponse)
async def read_customer_invoice(
    invoice_id: str,
    tenant: CurrentTenant = Depends(require_permission("customer_invoice:read")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    return await service.get_with_balance(tenant.organization_id, invoice_id)


@router.patch("/{invoice_id}", response_model=CustomerInvoiceResponse)
async def update_customer_invoice(
    invoice_id: str,
    invoice_in: CustomerInvoiceUpdate,
    tenant: CurrentTenant = Depends(require_permission("customer_invoice:update")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    return await service.update(tenant.organization_id, invoice_id, tenant.user_id, invoice_in)


@router.post(
    "/{invoice_id}/accounting-entry",
    response_model=JournalEntryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_customer_invoice_accounting_entry(
    invoice_id: str,
    mapping: CustomerInvoiceAccountingEntryCreate,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:create")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    return await service.create_accounting_entry(
        tenant.organization_id,
        tenant.user_id,
        invoice_id,
        mapping,
    )


@router.get(
    "/{invoice_id}/accounting-entry",
    response_model=JournalEntryResponse,
)
async def read_customer_invoice_accounting_entry(
    invoice_id: str,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:read")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    return await service.get_accounting_entry(tenant.organization_id, invoice_id)


@router.post(
    "/{invoice_id}/accounting-entry/{journal_entry_id}/void-request",
    response_model=CustomerInvoiceAccountingEntryVoidEventResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_customer_invoice_accounting_entry_void(
    invoice_id: str,
    journal_entry_id: str,
    data: CustomerInvoiceAccountingEntryVoidRequest,
    tenant: CurrentTenant = Depends(require_permission("customer_invoice:request_accounting_entry_void")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    return await service.request_accounting_entry_void(
        tenant.organization_id, tenant.user_id, invoice_id, journal_entry_id, data.reason
    )


@router.post(
    "/{invoice_id}/accounting-entry/{journal_entry_id}/void-decision",
    response_model=CustomerInvoiceAccountingEntryVoidEventResponse,
)
async def decide_customer_invoice_accounting_entry_void(
    invoice_id: str,
    journal_entry_id: str,
    data: CustomerInvoiceAccountingEntryVoidDecision,
    tenant: CurrentTenant = Depends(require_permission("customer_invoice:decide_accounting_entry_void")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    return await service.decide_accounting_entry_void(
        tenant.organization_id, tenant.user_id, invoice_id, journal_entry_id, data.approve, data.reason
    )


@router.get(
    "/{invoice_id}/accounting-entry/{journal_entry_id}/void-lifecycle",
    response_model=CustomerInvoiceAccountingEntryVoidLifecycleResponse,
)
async def read_customer_invoice_accounting_entry_void_lifecycle(
    invoice_id: str,
    journal_entry_id: str,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:read")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    return await service.get_accounting_entry_void_lifecycle(
        tenant.organization_id, invoice_id, journal_entry_id
    )


@router.post("/{invoice_id}/issue", response_model=CustomerInvoiceResponse)
async def issue_customer_invoice(
    invoice_id: str,
    tenant: CurrentTenant = Depends(require_permission("customer_invoice:issue")),
    service: CustomerInvoiceService = Depends(get_customer_invoice_service),
):
    invoice = await service.issue(tenant.organization_id, invoice_id, tenant.user_id)
    return await service.get_with_balance(tenant.organization_id, invoice.id)
