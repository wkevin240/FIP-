from datetime import date

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.db.session import get_db
from app.schemas.treasury.bank_reconciliation_status import BankTransactionReconciliationStatusResponse
from app.schemas.treasury.bank_reconciliation_worklist import (
    BankReconciliationWorklistResponse,
    BankReconciliationWorklistSummaryResponse,
    BankReconciliationPortfolioSummaryResponse,
    ReconciliationWorklistStatus,
)
from app.schemas.treasury.bank_reconciliation_ledger_link import (
    BankReconciliationLedgerLinkCreate,
    BankReconciliationLedgerLinkResponse,
)
from app.schemas.treasury.bank_reconciliation_event import (
    BankReceiptMatchConfirmCreate,
    BankReceiptMatchProposalCreate,
    BankReceiptMatchReasonCreate,
    BankReconciliationEventResponse,
)
from app.services.treasury.customer_receipt_ledger_link_service import (
    CustomerReceiptLedgerLinkService,
)
from app.services.treasury.customer_receipt_reconciliation_service import (
    CustomerReceiptReconciliationService,
)

router = APIRouter()


def get_service(
    session: AsyncSession = Depends(get_db),
) -> CustomerReceiptReconciliationService:
    return CustomerReceiptReconciliationService(session)


@router.post(
    "/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/proposals",
    response_model=BankReconciliationEventResponse,
    status_code=status.HTTP_201_CREATED,
)
async def propose_customer_receipt_reconciliation(
    treasury_bank_account_id: str,
    transaction_id: str,
    payload: BankReceiptMatchProposalCreate,
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:propose")
    ),
    service: CustomerReceiptReconciliationService = Depends(get_service),
) -> BankReconciliationEventResponse:
    return await service.propose(
        tenant.organization_id,
        tenant.user_id,
        treasury_bank_account_id,
        transaction_id,
        payload.receipt_id,
        payload.idempotency_key,
    )


@router.post(
    "/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/proposals/{proposal_id}/confirm",
    response_model=BankReconciliationEventResponse,
)
async def confirm_customer_receipt_reconciliation(
    treasury_bank_account_id: str,
    transaction_id: str,
    proposal_id: str,
    payload: BankReceiptMatchConfirmCreate,
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:decide")
    ),
    service: CustomerReceiptReconciliationService = Depends(get_service),
) -> BankReconciliationEventResponse:
    return await service.confirm(
        tenant.organization_id,
        tenant.user_id,
        treasury_bank_account_id,
        transaction_id,
        proposal_id,
        payload.idempotency_key,
    )


@router.post(
    "/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/proposals/{proposal_id}/reject",
    response_model=BankReconciliationEventResponse,
)
async def reject_customer_receipt_reconciliation(
    treasury_bank_account_id: str,
    transaction_id: str,
    proposal_id: str,
    payload: BankReceiptMatchReasonCreate,
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:decide")
    ),
    service: CustomerReceiptReconciliationService = Depends(get_service),
) -> BankReconciliationEventResponse:
    return await service.reject(
        tenant.organization_id,
        tenant.user_id,
        treasury_bank_account_id,
        transaction_id,
        proposal_id,
        payload.idempotency_key,
        payload.reason,
    )


@router.post(
    "/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/confirmations/{confirmation_event_id}/reversal",
    response_model=BankReconciliationEventResponse,
)
async def reverse_customer_receipt_reconciliation(
    treasury_bank_account_id: str,
    transaction_id: str,
    confirmation_event_id: str,
    payload: BankReceiptMatchReasonCreate,
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:reverse")
    ),
    service: CustomerReceiptReconciliationService = Depends(get_service),
) -> BankReconciliationEventResponse:
    return await service.reverse(
        tenant.organization_id,
        tenant.user_id,
        treasury_bank_account_id,
        transaction_id,
        confirmation_event_id,
        payload.idempotency_key,
        payload.reason,
    )


@router.get(
    "/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/events",
    response_model=list[BankReconciliationEventResponse],
)
async def read_customer_receipt_reconciliation_history(
    treasury_bank_account_id: str,
    transaction_id: str,
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:read")
    ),
    service: CustomerReceiptReconciliationService = Depends(get_service),
) -> list[BankReconciliationEventResponse]:
    return await service.history(
        tenant.organization_id,
        treasury_bank_account_id,
        transaction_id,
    )


@router.get(
    "/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/status",
    response_model=BankTransactionReconciliationStatusResponse,
)
async def read_customer_receipt_reconciliation_status(
    treasury_bank_account_id: str,
    transaction_id: str,
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:read")
    ),
    service: CustomerReceiptReconciliationService = Depends(get_service),
) -> BankTransactionReconciliationStatusResponse:
    return await service.reconciliation_status(
        tenant.organization_id,
        treasury_bank_account_id,
        transaction_id,
    )



def get_ledger_link_service(
    session: AsyncSession = Depends(get_db),
) -> CustomerReceiptLedgerLinkService:
    return CustomerReceiptLedgerLinkService(session)


@router.post(
    "/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/confirmations/{confirmation_event_id}/ledger-links",
    response_model=BankReconciliationLedgerLinkResponse,
    status_code=status.HTTP_201_CREATED,
)
async def link_customer_receipt_reconciliation_to_ledger(
    treasury_bank_account_id: str,
    transaction_id: str,
    confirmation_event_id: str,
    payload: BankReconciliationLedgerLinkCreate,
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:link_ledger")
    ),
    service: CustomerReceiptLedgerLinkService = Depends(get_ledger_link_service),
) -> BankReconciliationLedgerLinkResponse:
    return await service.link_posted_entry(
        tenant.organization_id,
        tenant.user_id,
        treasury_bank_account_id,
        transaction_id,
        confirmation_event_id,
        payload.journal_entry_id,
        payload.idempotency_key,
    )


@router.get(
    "/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/confirmations/{confirmation_event_id}/ledger-links",
    response_model=list[BankReconciliationLedgerLinkResponse],
)
async def read_customer_receipt_reconciliation_ledger_links(
    treasury_bank_account_id: str,
    transaction_id: str,
    confirmation_event_id: str,
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:read")
    ),
    service: CustomerReceiptLedgerLinkService = Depends(get_ledger_link_service),
) -> list[BankReconciliationLedgerLinkResponse]:
    return await service.list_links(
        tenant.organization_id,
        treasury_bank_account_id,
        transaction_id,
        confirmation_event_id,
    )



@router.get(
    "/accounts/{treasury_bank_account_id}/customer-reconciliation/worklist",
    response_model=BankReconciliationWorklistResponse,
)
async def read_customer_receipt_reconciliation_worklist(
    treasury_bank_account_id: str,
    status_filter: ReconciliationWorklistStatus | None = Query(default=None, alias="status"),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    cursor: str | None = Query(default=None, max_length=512),
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:read")
    ),
    service: CustomerReceiptReconciliationService = Depends(get_service),
) -> BankReconciliationWorklistResponse:
    return await service.reconciliation_worklist(
        tenant.organization_id,
        treasury_bank_account_id,
        status_filter=status_filter,
        start_date=start_date,
        end_date=end_date,
        limit=limit,
        cursor=cursor,
    )



@router.get(
    "/accounts/{treasury_bank_account_id}/customer-reconciliation/summary",
    response_model=BankReconciliationWorklistSummaryResponse,
)
async def read_customer_receipt_reconciliation_summary(
    treasury_bank_account_id: str,
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:read")
    ),
    service: CustomerReceiptReconciliationService = Depends(get_service),
) -> BankReconciliationWorklistSummaryResponse:
    return await service.reconciliation_summary(
        tenant.organization_id,
        treasury_bank_account_id,
        start_date=start_date,
        end_date=end_date,
    )


@router.get(
    "/customer-reconciliation/portfolio-summary",
    response_model=BankReconciliationPortfolioSummaryResponse,
)
async def read_customer_receipt_reconciliation_portfolio_summary(
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    tenant: CurrentTenant = Depends(
        require_permission("treasury_receipt_matching:read")
    ),
    service: CustomerReceiptReconciliationService = Depends(get_service),
) -> BankReconciliationPortfolioSummaryResponse:
    return await service.reconciliation_portfolio_summary(
        tenant.organization_id,
        start_date=start_date,
        end_date=end_date,
    )
