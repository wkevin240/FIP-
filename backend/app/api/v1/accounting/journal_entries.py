from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.db.session import get_db
from app.schemas.accounting.journal_entry import (
    JournalEntryCreate,
    JournalEntryResponse,
    JournalEntryReverse,
    JournalEntryReversalDecision,
    JournalEntryReversalDecisionResponse,
    JournalEntryReversalLifecycleResponse,
    JournalEntryReversalRequest,
    JournalEntryReversalEventResponse,
)
from app.services.accounting.journal_entry_service import JournalEntryService

router = APIRouter()


def get_journal_entry_service(db: AsyncSession = Depends(get_db)) -> JournalEntryService:
    return JournalEntryService(db)


@router.post("/", response_model=JournalEntryResponse, status_code=status.HTTP_201_CREATED)
async def create_journal_entry(
    entry_in: JournalEntryCreate,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:create")),
    service: JournalEntryService = Depends(get_journal_entry_service),
):
    return await service.create(tenant.organization_id, tenant.user_id, entry_in)


@router.get("/{entry_id}", response_model=JournalEntryResponse)
async def read_journal_entry(
    entry_id: str,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:read")),
    service: JournalEntryService = Depends(get_journal_entry_service),
):
    return await service.get(tenant.organization_id, entry_id)


@router.post("/{entry_id}/post", response_model=JournalEntryResponse)
async def post_journal_entry(
    entry_id: str,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:post")),
    service: JournalEntryService = Depends(get_journal_entry_service),
):
    return await service.post(tenant.organization_id, entry_id, tenant.user_id)


@router.post("/{entry_id}/reverse", response_model=JournalEntryResponse, status_code=status.HTTP_201_CREATED)
async def reverse_journal_entry(
    entry_id: str,
    reverse_in: JournalEntryReverse,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:reverse")),
    service: JournalEntryService = Depends(get_journal_entry_service),
):
    return await service.reverse(tenant.organization_id, entry_id, tenant.user_id, reverse_in)



@router.post(
    "/{entry_id}/reversal-requests",
    response_model=JournalEntryReversalEventResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_journal_entry_reversal(
    entry_id: str,
    data: JournalEntryReversalRequest,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:request_reversal")),
    service: JournalEntryService = Depends(get_journal_entry_service),
):
    return await service.request_reversal(
        tenant.organization_id, entry_id, tenant.user_id, data.reason
    )


@router.post(
    "/{entry_id}/reversal-requests/{request_id}/decision",
    response_model=JournalEntryReversalDecisionResponse,
)
async def decide_journal_entry_reversal(
    entry_id: str,
    request_id: str,
    data: JournalEntryReversalDecision,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:decide_reversal")),
    service: JournalEntryService = Depends(get_journal_entry_service),
):
    return await service.decide_reversal(
        tenant.organization_id, entry_id, request_id, tenant.user_id, data
    )


@router.get(
    "/{entry_id}/reversal-lifecycle",
    response_model=JournalEntryReversalLifecycleResponse,
)
async def read_journal_entry_reversal_lifecycle(
    entry_id: str,
    tenant: CurrentTenant = Depends(require_permission("journal_entry:read")),
    service: JournalEntryService = Depends(get_journal_entry_service),
):
    return await service.get_reversal_lifecycle(tenant.organization_id, entry_id)
