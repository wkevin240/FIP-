from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.audit.audit_context import AuditContext
from app.models.accounting.account import Account
from app.models.organization import Organization
from app.models.supplier import Supplier
from app.models.supplier_invoice import SupplierInvoice, SupplierInvoiceStatus
from app.models.supplier_invoice_accounting_coding import (
    SupplierInvoiceAccountingCoding,
    SupplierInvoiceAccountingCodingLine,
)
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.schemas.supplier_invoice_accounting_coding import (
    SupplierInvoiceAccountingCodingCreate,
    SupplierInvoiceAccountingCodingResponse,
)


class SupplierInvoiceAccountingCodingService:
    """Persist explicit, reviewed account coding without creating a journal entry."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _request_hash(
        invoice_id: str,
        data: SupplierInvoiceAccountingCodingCreate,
    ) -> str:
        payload = {
            "invoice_id": invoice_id,
            "coding": data.model_dump(mode="json"),
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _audit_payload(coding: SupplierInvoiceAccountingCoding) -> dict:
        return {
            "coding_id": coding.id,
            "invoice_id": coding.invoice_id,
            "version": coding.version,
            "currency_code": coding.currency_code_snapshot,
            "subtotal": str(coding.subtotal_snapshot),
            "tax_amount": str(coding.tax_amount_snapshot),
            "total_amount": str(coding.total_amount_snapshot),
            "payable_account_id": coding.payable_account_id,
            "tax_component_account_id": coding.tax_component_account_id,
            "status": coding.status,
            "created_by": coding.created_by,
            "decided_by": coding.decided_by,
            "decision_reason": coding.decision_reason,
            "lines": [
                {
                    "line_number": line.line_number,
                    "account_id": line.account_id,
                    "amount": str(line.amount),
                    "description": line.description,
                }
                for line in coding.lines
            ],
        }

    async def _load_invoice_for_update(
        self,
        organization_id: str,
        invoice_id: str,
    ) -> SupplierInvoice:
        invoice = await self.session.scalar(
            select(SupplierInvoice)
            .where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.id == invoice_id,
            )
            .with_for_update()
        )
        if invoice is None:
            raise HTTPException(status_code=404, detail="Supplier invoice not found")
        if invoice.status != SupplierInvoiceStatus.APPROVED:
            raise HTTPException(
                status_code=409,
                detail="Accounting coding requires an approved supplier invoice",
            )
        supplier = await self.session.scalar(
            select(Supplier).where(
                Supplier.organization_id == organization_id,
                Supplier.id == invoice.supplier_id,
            )
        )
        if supplier is None or not supplier.is_active:
            raise HTTPException(
                status_code=409,
                detail="Supplier must remain active for accounting coding",
            )
        return invoice

    async def _require_functional_currency(
        self,
        organization_id: str,
        invoice: SupplierInvoice,
    ) -> str:
        organization = await self.session.scalar(
            select(Organization).where(Organization.id == organization_id)
        )
        if organization is None:
            raise HTTPException(status_code=404, detail="Organization not found")
        currency_code = organization.functional_currency_code
        if currency_code is None:
            raise HTTPException(
                status_code=409,
                detail="Organization functional currency must be configured before supplier-invoice coding",
            )
        if invoice.currency_code != currency_code:
            raise HTTPException(
                status_code=409,
                detail="Foreign-currency supplier invoices are not supported by this coding workflow",
            )
        return currency_code

    async def _validate_accounts(
        self,
        organization_id: str,
        payable_account_id: str,
        tax_component_account_id: str | None,
        debit_account_ids: list[str],
    ) -> None:
        expected: dict[str, set[str]] = {
            payable_account_id: {"LIABILITY"},
        }
        for account_id in debit_account_ids:
            expected.setdefault(account_id, set()).update({"ASSET", "EXPENSE"})
        if tax_component_account_id is not None:
            expected.setdefault(tax_component_account_id, set()).update({"ASSET", "EXPENSE"})

        accounts = list(
            await self.session.scalars(
                select(Account)
                .where(
                    Account.organization_id == organization_id,
                    Account.id.in_(list(expected)),
                )
                .with_for_update()
            )
        )
        by_id = {account.id: account for account in accounts}
        for account_id, allowed_types in expected.items():
            account = by_id.get(account_id)
            if account is None or not account.is_active:
                raise HTTPException(
                    status_code=422,
                    detail="All coding accounts must be active accounts belonging to this organization",
                )
            if account.account_type not in allowed_types:
                if account_id == payable_account_id:
                    detail = "Supplier payable account must be a liability account"
                else:
                    detail = "Debit allocation accounts must be asset or expense accounts"
                raise HTTPException(status_code=422, detail=detail)

    async def create_coding(
        self,
        organization_id: str,
        actor_id: str,
        invoice_id: str,
        idempotency_key: str,
        data: SupplierInvoiceAccountingCodingCreate,
    ) -> SupplierInvoiceAccountingCoding:
        normalized_key = idempotency_key.strip()
        if not normalized_key:
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key must not be blank",
            )
        if len(normalized_key) > 128:
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key cannot exceed 128 characters",
            )

        request_hash = self._request_hash(invoice_id, data)
        invoice = await self._load_invoice_for_update(organization_id, invoice_id)
        if actor_id in {invoice.created_by, invoice.approved_by}:
            raise HTTPException(
                status_code=403,
                detail="Accounting coding creator must differ from the invoice creator and approver",
            )
        currency_code = await self._require_functional_currency(organization_id, invoice)

        existing_key = await self.session.scalar(
            select(SupplierInvoiceAccountingCoding)
            .options(selectinload(SupplierInvoiceAccountingCoding.lines))
            .where(
                SupplierInvoiceAccountingCoding.organization_id == organization_id,
                SupplierInvoiceAccountingCoding.idempotency_key == normalized_key,
            )
        )
        if existing_key is not None:
            if (
                existing_key.invoice_id != invoice_id
                or existing_key.request_hash != request_hash
            ):
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency-Key was already used for a different accounting coding request",
                )
            return existing_key

        active_coding = await self.session.scalar(
            select(SupplierInvoiceAccountingCoding)
            .where(
                SupplierInvoiceAccountingCoding.organization_id == organization_id,
                SupplierInvoiceAccountingCoding.invoice_id == invoice_id,
                SupplierInvoiceAccountingCoding.status.in_(("DRAFT", "APPROVED")),
            )
            .with_for_update()
        )
        if active_coding is not None:
            raise HTTPException(
                status_code=409,
                detail="Supplier invoice already has an active accounting coding",
            )

        subtotal = Decimal(invoice.subtotal).quantize(Decimal("0.01"))
        tax_amount = Decimal(invoice.tax_amount).quantize(Decimal("0.01"))
        total_amount = Decimal(invoice.total_amount).quantize(Decimal("0.01"))
        allocated_subtotal = sum(
            (Decimal(line.amount) for line in data.debit_allocations),
            Decimal("0.00"),
        )
        if allocated_subtotal != subtotal:
            raise HTTPException(
                status_code=422,
                detail="Subtotal debit allocations must equal the invoice subtotal exactly",
            )
        if subtotal > 0 and not data.debit_allocations:
            raise HTTPException(
                status_code=422,
                detail="At least one debit allocation is required for a positive invoice subtotal",
            )
        if tax_amount > 0 and data.tax_component_account_id is None:
            raise HTTPException(
                status_code=422,
                detail="An explicit tax-component account is required when the invoice has a tax amount",
            )
        if tax_amount == 0 and data.tax_component_account_id is not None:
            raise HTTPException(
                status_code=422,
                detail="A tax-component account is not allowed when the invoice tax amount is zero",
            )
        if data.tax_component_account_id == data.payable_account_id:
            raise HTTPException(
                status_code=422,
                detail="Tax-component account cannot be the supplier payable account",
            )
        if total_amount <= 0:
            raise HTTPException(
                status_code=422,
                detail="Only positive supplier invoices can receive accounting coding",
            )

        await self._validate_accounts(
            organization_id,
            data.payable_account_id,
            data.tax_component_account_id,
            [line.account_id for line in data.debit_allocations],
        )
        latest_version = await self.session.scalar(
            select(func.coalesce(func.max(SupplierInvoiceAccountingCoding.version), 0)).where(
                SupplierInvoiceAccountingCoding.organization_id == organization_id,
                SupplierInvoiceAccountingCoding.invoice_id == invoice_id,
            )
        )

        coding = SupplierInvoiceAccountingCoding(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            invoice_id=invoice_id,
            version=int(latest_version or 0) + 1,
            currency_code_snapshot=currency_code,
            subtotal_snapshot=subtotal,
            tax_amount_snapshot=tax_amount,
            total_amount_snapshot=total_amount,
            payable_account_id=data.payable_account_id,
            tax_component_account_id=data.tax_component_account_id,
            status="DRAFT",
            idempotency_key=normalized_key,
            request_hash=request_hash,
            created_by=actor_id,
        )
        coding.lines = [
            SupplierInvoiceAccountingCodingLine(
                organization_id=organization_id,
                line_number=index,
                account_id=line.account_id,
                amount=line.amount,
                description=line.description,
            )
            for index, line in enumerate(data.debit_allocations, start=1)
        ]
        self.session.add(coding)

        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="SUPPLIER_INVOICE_ACCOUNTING_CODING_CREATED",
                ),
                entity_type="supplier_invoice_accounting_coding",
                entity_id=coding.id,
                payload=self._audit_payload(coding),
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            existing = await self.session.scalar(
                select(SupplierInvoiceAccountingCoding)
                .options(selectinload(SupplierInvoiceAccountingCoding.lines))
                .where(
                    SupplierInvoiceAccountingCoding.organization_id == organization_id,
                    SupplierInvoiceAccountingCoding.idempotency_key == normalized_key,
                )
            )
            if existing is not None and existing.invoice_id == invoice_id and existing.request_hash == request_hash:
                return existing
            raise HTTPException(
                status_code=409,
                detail="Supplier invoice accounting coding conflicts with existing data",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise
        return coding

    async def get_latest(
        self,
        organization_id: str,
        invoice_id: str,
    ) -> SupplierInvoiceAccountingCoding:
        invoice_exists = await self.session.scalar(
            select(SupplierInvoice.id).where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.id == invoice_id,
            )
        )
        if invoice_exists is None:
            raise HTTPException(status_code=404, detail="Supplier invoice not found")
        coding = await self.session.scalar(
            select(SupplierInvoiceAccountingCoding)
            .options(selectinload(SupplierInvoiceAccountingCoding.lines))
            .where(
                SupplierInvoiceAccountingCoding.organization_id == organization_id,
                SupplierInvoiceAccountingCoding.invoice_id == invoice_id,
            )
            .order_by(SupplierInvoiceAccountingCoding.version.desc())
            .limit(1)
        )
        if coding is None:
            raise HTTPException(
                status_code=404,
                detail="Supplier invoice accounting coding not found",
            )
        return coding

    async def decide_coding(
        self,
        organization_id: str,
        actor_id: str,
        invoice_id: str,
        coding_id: str,
        *,
        approve: bool,
        reason: str | None = None,
    ) -> SupplierInvoiceAccountingCoding:
        invoice = await self._load_invoice_for_update(organization_id, invoice_id)
        coding = await self.session.scalar(
            select(SupplierInvoiceAccountingCoding)
            .options(selectinload(SupplierInvoiceAccountingCoding.lines))
            .where(
                SupplierInvoiceAccountingCoding.organization_id == organization_id,
                SupplierInvoiceAccountingCoding.invoice_id == invoice_id,
                SupplierInvoiceAccountingCoding.id == coding_id,
            )
            .with_for_update()
        )
        if coding is None:
            raise HTTPException(status_code=404, detail="Supplier invoice accounting coding not found")
        if coding.status != "DRAFT":
            raise HTTPException(status_code=409, detail="Only a DRAFT accounting coding can receive a decision")
        if actor_id in {coding.created_by, invoice.created_by, invoice.approved_by}:
            raise HTTPException(
                status_code=403,
                detail="Coding reviewer must differ from the invoice creator, invoice approver and coding creator",
            )
        if reason is not None:
            reason = reason.strip() or None
        if not approve and reason is None:
            raise HTTPException(
                status_code=422,
                detail="A rejection reason is required",
            )

        currency_code = await self._require_functional_currency(organization_id, invoice)
        if (
            coding.currency_code_snapshot != currency_code
            or coding.currency_code_snapshot != invoice.currency_code
            or Decimal(coding.subtotal_snapshot) != Decimal(invoice.subtotal)
            or Decimal(coding.tax_amount_snapshot) != Decimal(invoice.tax_amount)
            or Decimal(coding.total_amount_snapshot) != Decimal(invoice.total_amount)
        ):
            raise HTTPException(
                status_code=409,
                detail="Supplier invoice changed after accounting coding was prepared",
            )
        await self._validate_accounts(
            organization_id,
            coding.payable_account_id,
            coding.tax_component_account_id,
            [line.account_id for line in coding.lines],
        )

        coding.status = "APPROVED" if approve else "REJECTED"
        coding.decided_by = actor_id
        coding.decided_at = datetime.now(timezone.utc)
        coding.decision_reason = reason
        action = (
            "SUPPLIER_INVOICE_ACCOUNTING_CODING_APPROVED"
            if approve
            else "SUPPLIER_INVOICE_ACCOUNTING_CODING_REJECTED"
        )
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action=action,
                ),
                entity_type="supplier_invoice_accounting_coding",
                entity_id=coding.id,
                payload=self._audit_payload(coding),
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(
                status_code=409,
                detail="Supplier invoice accounting coding decision conflicts with existing data",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise
        return coding
