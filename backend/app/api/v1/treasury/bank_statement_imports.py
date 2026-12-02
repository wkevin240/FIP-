from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Header, Query, UploadFile, status
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CurrentTenant, require_permission
from app.core.validation import validate_pagination
from app.db.session import get_db
from app.schemas.treasury.bank_statement_import import (
    BankStatementImportResponse,
    BankStatementSourceIntegrityResponse,
    BankTransactionResponse,
)
from app.services.treasury.bank_statement_import_service import BankStatementImportService

router = APIRouter()


def get_service(db: AsyncSession = Depends(get_db)) -> BankStatementImportService:
    return BankStatementImportService(db)


@router.post(
    "/imports/csv",
    response_model=BankStatementImportResponse,
    status_code=status.HTTP_201_CREATED,
)
async def import_bank_statement_csv(
    treasury_bank_account_id: str = Form(..., min_length=1),
    statement_file: UploadFile = File(...),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=255),
    tenant: CurrentTenant = Depends(require_permission("bank_statement:import")),
    service: BankStatementImportService = Depends(get_service),
) -> BankStatementImportResponse:
    filename = statement_file.filename or "bank-statement.csv"
    content = await statement_file.read(service.MAX_CONTENT_BYTES + 1)
    return await service.import_csv(
        tenant.organization_id,
        tenant.user_id,
        treasury_bank_account_id,
        idempotency_key,
        filename,
        content,
    )


@router.get("/imports/{import_id}", response_model=BankStatementImportResponse)
async def read_bank_statement_import(
    import_id: str,
    tenant: CurrentTenant = Depends(require_permission("bank_statement:read")),
    service: BankStatementImportService = Depends(get_service),
) -> BankStatementImportResponse:
    return await service.get_import(tenant.organization_id, import_id)


@router.post(
    "/imports/{import_id}/source-integrity-check",
    response_model=BankStatementSourceIntegrityResponse,
)
async def verify_bank_statement_source_integrity(
    import_id: str,
    tenant: CurrentTenant = Depends(require_permission("bank_statement:read")),
    service: BankStatementImportService = Depends(get_service),
) -> BankStatementSourceIntegrityResponse:
    return await service.verify_source_integrity(
        tenant.organization_id,
        tenant.user_id,
        import_id,
    )


@router.get("/imports/{import_id}/source", response_class=Response)
async def read_bank_statement_import_source(
    import_id: str,
    tenant: CurrentTenant = Depends(require_permission("bank_statement:read")),
    service: BankStatementImportService = Depends(get_service),
) -> Response:
    filename, content, content_hash = await service.get_source(
        tenant.organization_id,
        tenant.user_id,
        import_id,
    )
    return Response(
        content=content,
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename, safe='')}",
            "Cache-Control": "private, no-store",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "ETag": f'"{content_hash}"',
        },
    )


@router.get(
    "/accounts/{treasury_bank_account_id}/transactions",
    response_model=list[BankTransactionResponse],
)
async def read_bank_transactions(
    treasury_bank_account_id: str,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=100),
    tenant: CurrentTenant = Depends(require_permission("bank_statement:read")),
    service: BankStatementImportService = Depends(get_service),
) -> list[BankTransactionResponse]:
    skip, limit = validate_pagination(skip, limit)
    return await service.list_transactions(
        tenant.organization_id,
        treasury_bank_account_id,
        skip=skip,
        limit=limit,
    )
