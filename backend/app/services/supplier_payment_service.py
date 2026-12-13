from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.audit_context import AuditContext
from app.core.config import settings
from app.models.supplier import Supplier
from app.models.supplier_invoice import SupplierInvoice, SupplierInvoiceStatus
from app.models.supplier_payment import SupplierPayment, SupplierPaymentAllocation, SupplierPaymentReversal
from app.models.supplier_payment_bank_reconciliation_event import SupplierPaymentBankReconciliationEvent
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.repositories.supplier_repository import SupplierRepository
from app.schemas.supplier_payment import (
    SupplierPaymentAllocationCreate,
    SupplierPaymentCreate,
    SupplierPaymentReverse,
    SupplierPaymentWorklistStatus,
)
from app.services.accounting.fiscal_period_mutation_guard import lock_open_fiscal_periods_for_dates

CENT = Decimal("0.01")


class SupplierPaymentService:
    """Record supplier payments and allocate them without posting accounting entries."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.supplier_repository = SupplierRepository(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _same_payment(payment: SupplierPayment, data: SupplierPaymentCreate) -> bool:
        return (
            payment.supplier_id == data.supplier_id
            and payment.payment_reference == data.payment_reference
            and payment.payment_date == data.payment_date
            and payment.currency_code == data.currency_code
            and Decimal(payment.amount) == data.amount
            and payment.payment_method == data.payment_method.value
            and payment.notes == data.notes
        )

    @staticmethod
    def _same_allocation(allocation: SupplierPaymentAllocation, payment_id: str, data: SupplierPaymentAllocationCreate) -> bool:
        return (
            allocation.payment_id == payment_id
            and allocation.invoice_id == data.invoice_id
            and Decimal(allocation.amount) == data.amount
        )

    @staticmethod
    def _same_reversal(reversal: SupplierPaymentReversal, payment_id: str, data: SupplierPaymentReverse) -> bool:
        return reversal.payment_id == payment_id and reversal.reason == data.reason

    @staticmethod
    def _latest_reconciliation_events(organization_id: str):
        """Return the latest reconciliation event per bank transaction within one tenant."""
        return (
            select(
                SupplierPaymentBankReconciliationEvent.organization_id.label("organization_id"),
                SupplierPaymentBankReconciliationEvent.bank_transaction_id.label("bank_transaction_id"),
                func.max(SupplierPaymentBankReconciliationEvent.event_sequence).label("event_sequence"),
            )
            .where(SupplierPaymentBankReconciliationEvent.organization_id == organization_id)
            .group_by(
                SupplierPaymentBankReconciliationEvent.organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id,
            )
            .subquery()
        )

    async def _payment_response(self, organization_id: str, payment_id: str) -> dict:
        allocation_summary = (
            select(
                SupplierPaymentAllocation.organization_id.label("organization_id"),
                SupplierPaymentAllocation.payment_id.label("payment_id"),
                func.sum(SupplierPaymentAllocation.amount).label("allocated_amount"),
                func.count(SupplierPaymentAllocation.id).label("allocation_count"),
            )
            .group_by(
                SupplierPaymentAllocation.organization_id,
                SupplierPaymentAllocation.payment_id,
            )
            .subquery()
        )
        row = (
            await self.session.execute(
                select(
                    SupplierPayment,
                    Supplier.code,
                    Supplier.legal_name,
                    SupplierPaymentReversal.id,
                    SupplierPaymentReversal.reversed_at,
                    SupplierPaymentReversal.reason,
                    SupplierPaymentReversal.reversed_by,
                    allocation_summary.c.allocated_amount,
                    allocation_summary.c.allocation_count,
                )
                .join(
                    Supplier,
                    and_(
                        Supplier.organization_id == SupplierPayment.organization_id,
                        Supplier.id == SupplierPayment.supplier_id,
                    ),
                )
                .outerjoin(
                    SupplierPaymentReversal,
                    and_(
                        SupplierPaymentReversal.organization_id == SupplierPayment.organization_id,
                        SupplierPaymentReversal.payment_id == SupplierPayment.id,
                    ),
                )
                .outerjoin(
                    allocation_summary,
                    and_(
                        allocation_summary.c.organization_id == SupplierPayment.organization_id,
                        allocation_summary.c.payment_id == SupplierPayment.id,
                    ),
                )
                .where(
                    SupplierPayment.organization_id == organization_id,
                    SupplierPayment.id == payment_id,
                )
            )
        ).one_or_none()
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier payment not found")

        (
            payment,
            current_supplier_code,
            current_supplier_name,
            reversal_id,
            reversed_at,
            reversal_reason,
            reversed_by,
            allocated_raw,
            count_raw,
        ) = row
        historical_allocated = Decimal(allocated_raw or 0).quantize(CENT)
        historical_allocation_count = int(count_raw or 0)
        payment_amount = Decimal(payment.amount).quantize(CENT)
        if historical_allocated > payment_amount:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Supplier payment allocations exceed its recorded amount",
            )
        if reversed_at is not None:
            allocated = Decimal("0.00")
            allocation_count = 0
            unapplied = Decimal("0.00")
            payment_status = "REVERSED"
        else:
            allocated = historical_allocated
            allocation_count = historical_allocation_count
            unapplied = (Decimal(payment.amount) - allocated).quantize(CENT)
            if unapplied < 0:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Supplier payment allocations exceed its recorded amount",
                )
            payment_status = (
                "UNAPPLIED"
                if allocated == 0
                else "FULLY_ALLOCATED"
                if unapplied == 0
                else "PARTIALLY_ALLOCATED"
            )
        return {
            "id": payment.id,
            "organization_id": payment.organization_id,
            "supplier_id": payment.supplier_id,
            "supplier_code": payment.supplier_code_snapshot or current_supplier_code,
            "supplier_name": payment.supplier_name_snapshot or current_supplier_name,
            "supplier_identity_source": (
                "PAYMENT_SNAPSHOT"
                if payment.supplier_code_snapshot is not None
                else "CURRENT_SUPPLIER_MASTER"
            ),
            "payment_reference": payment.payment_reference,
            "payment_date": payment.payment_date,
            "currency_code": payment.currency_code,
            "amount": Decimal(payment.amount).quantize(CENT),
            "payment_method": payment.payment_method,
            "notes": payment.notes,
            "created_by": payment.created_by,
            "created_at": payment.created_at,
            "status": payment_status,
            "allocated_amount": allocated,
            "unapplied_amount": unapplied,
            "allocation_count": allocation_count,
            "active_allocated_amount": allocated,
            "active_allocation_count": allocation_count,
            "historical_allocated_amount": historical_allocated,
            "historical_allocation_count": historical_allocation_count,
            "reversed_at": reversed_at,
            "reversal_id": reversal_id,
            "reversal_reason": reversal_reason,
            "reversed_by": reversed_by,
        }

    async def get(self, organization_id: str, payment_id: str) -> dict:
        return await self._payment_response(organization_id, payment_id)

    @staticmethod
    def _allocation_cursor_signature(payload: bytes) -> bytes:
        key = settings.SECRET_KEY.encode("utf-8")
        return hmac.new(key, b"fip:supplier-payment-allocations:v1\x00" + payload, hashlib.sha256).digest()

    @classmethod
    def _encode_allocation_cursor(
        cls, organization_id: str, payment_id: str, created_at: datetime, allocation_id: str
    ) -> str:
        payload = json.dumps(
            {
                "v": 1,
                "organization_id": organization_id,
                "payment_id": payment_id,
                "created_at": created_at.isoformat(),
                "allocation_id": allocation_id,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        signature = base64.urlsafe_b64encode(cls._allocation_cursor_signature(payload)).decode("ascii").rstrip("=")
        return f"{encoded}.{signature}"

    @classmethod
    def _decode_allocation_cursor(
        cls, cursor: str, organization_id: str, payment_id: str
    ) -> tuple[datetime, str]:
        if not isinstance(cursor, str) or not cursor or len(cursor) > 1024:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid or incompatible supplier payment allocation cursor",
            )
        try:
            encoded, signed = cursor.split(".")
            alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
            if (
                not encoded
                or not signed
                or any(character not in alphabet for character in encoded)
                or any(character not in alphabet for character in signed)
            ):
                raise ValueError("encoding")
            raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
            signature = base64.b64decode(signed + "=" * (-len(signed) % 4), altchars=b"-_", validate=True)
            # Reject alternate base64url spellings (including non-zero unused
            # pad bits). A cursor has one canonical textual representation.
            if (
                base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != encoded
                or base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=") != signed
            ):
                raise ValueError("non-canonical base64url")
            if len(signature) != hashlib.sha256().digest_size or not hmac.compare_digest(signature, cls._allocation_cursor_signature(raw)):
                raise ValueError("signature")
            def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("duplicate key")
                    result[key] = value
                return result

            payload = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
            expected_keys = {"v", "organization_id", "payment_id", "created_at", "allocation_id"}
            if (
                not isinstance(payload, dict)
                or set(payload) != expected_keys
                or type(payload.get("v")) is not int
                or payload["v"] != 1
                or payload.get("organization_id") != organization_id
                or payload.get("payment_id") != payment_id
                or not isinstance(payload.get("created_at"), str)
            ):
                raise ValueError("scope")
            created_at = datetime.fromisoformat(payload["created_at"])
            if created_at.isoformat() != payload["created_at"]:
                raise ValueError("non-canonical timestamp")
            allocation_id = payload["allocation_id"]
            if created_at.tzinfo is None or not isinstance(allocation_id, str) or not allocation_id or len(allocation_id) > 128:
                raise ValueError("position")
            return created_at, allocation_id
        except (ValueError, TypeError, KeyError, UnicodeDecodeError, binascii.Error):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid or incompatible supplier payment allocation cursor",
            ) from None

    async def list_allocations(
        self,
        organization_id: str,
        payment_id: str,
        *,
        limit: int = 100,
        cursor: str | None = None,
    ) -> dict:
        if type(limit) is not int or limit < 1 or limit > 500:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="limit must be an integer between 1 and 500",
            )
        position = self._decode_allocation_cursor(cursor, organization_id, payment_id) if cursor is not None else None
        statement = (
            select(
                SupplierPaymentAllocation,
                SupplierInvoice.invoice_number,
                SupplierInvoice.invoice_date,
                SupplierInvoice.due_date,
                SupplierInvoice.currency_code,
                SupplierInvoice.status,
            )
            .join(
                SupplierPayment,
                and_(
                    SupplierPayment.organization_id == SupplierPaymentAllocation.organization_id,
                    SupplierPayment.id == SupplierPaymentAllocation.payment_id,
                ),
            )
            .outerjoin(
                SupplierInvoice,
                and_(
                    SupplierInvoice.organization_id == SupplierPaymentAllocation.organization_id,
                    SupplierInvoice.id == SupplierPaymentAllocation.invoice_id,
                ),
            )
            .where(
                SupplierPaymentAllocation.organization_id == organization_id,
                SupplierPaymentAllocation.payment_id == payment_id,
            )
        )
        if position is not None:
            position_created_at, position_id = position
            statement = statement.where(
                or_(
                    SupplierPaymentAllocation.created_at > position_created_at,
                    and_(
                        SupplierPaymentAllocation.created_at == position_created_at,
                        SupplierPaymentAllocation.id > position_id,
                    ),
                )
            )
        statement = statement.order_by(
            SupplierPaymentAllocation.created_at.asc(),
            SupplierPaymentAllocation.id.asc(),
        ).limit(limit + 1)
        rows = (await self.session.execute(statement)).all()
        has_more = len(rows) > limit
        rows = rows[:limit]
        # An inner join would silently hide an allocation whose invoice is
        # missing or belongs to another tenant. Keep the allocation visible and
        # fail closed instead of presenting an incomplete payment history.
        if any(invoice_number is None for _, invoice_number, *_ in rows):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Supplier payment allocation references an unavailable invoice",
            )
        if not rows:
            payment_exists = await self.session.scalar(
                select(SupplierPayment.id).where(
                    SupplierPayment.organization_id == organization_id,
                    SupplierPayment.id == payment_id,
                )
            )
            if payment_exists is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Supplier payment not found",
                )
        items = [
            {
                "id": allocation.id,
                "organization_id": allocation.organization_id,
                "payment_id": allocation.payment_id,
                "invoice_id": allocation.invoice_id,
                "supplier_id": allocation.supplier_id,
                "amount": allocation.amount,
                "idempotency_key": allocation.idempotency_key,
                "created_by": allocation.created_by,
                "created_at": allocation.created_at,
                "invoice_number": invoice_number,
                "invoice_date": invoice_date,
                "due_date": due_date,
                "currency_code": currency_code,
                "invoice_status": invoice_status.value if hasattr(invoice_status, "value") else invoice_status,
            }
            for allocation, invoice_number, invoice_date, due_date, currency_code, invoice_status in rows
        ]
        next_cursor = None
        if has_more and rows:
            last_allocation = rows[-1][0]
            next_cursor = self._encode_allocation_cursor(
                organization_id, payment_id, last_allocation.created_at, last_allocation.id
            )
        return {"items": items, "next_cursor": next_cursor}

    @staticmethod
    def _worklist_cursor_filters(
        supplier_id: str | None,
        status_filter: SupplierPaymentWorklistStatus | None,
        payment_method: str | None,
        start_date: date | None,
        end_date: date | None,
    ) -> dict:
        return {
            "supplier_id": supplier_id,
            "status": status_filter.value if status_filter is not None else None,
            "payment_method": payment_method,
            "start_date": start_date.isoformat() if start_date is not None else None,
            "end_date": end_date.isoformat() if end_date is not None else None,
        }

    @staticmethod
    def _worklist_cursor_signature(payload: bytes) -> bytes:
        # Domain separation prevents this token from being confused with another
        # HMAC use that happens to share the application's signing secret.
        signing_key = settings.SECRET_KEY.encode("utf-8")
        message = b"fip:supplier-payment-worklist:v2\x00" + payload
        return hmac.new(signing_key, message, hashlib.sha256).digest()

    @staticmethod
    def _encode_worklist_cursor(
        organization_id: str,
        filters: dict,
        payment_date: date,
        payment_id: str,
    ) -> str:
        payload = {
            "version": 2,
            "organization_id": organization_id,
            "filters": filters,
            "payment_date": payment_date.isoformat(),
            "payment_id": payment_id,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        payload_part = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        signature = SupplierPaymentService._worklist_cursor_signature(raw)
        signature_part = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
        return f"{payload_part}.{signature_part}"

    @staticmethod
    def _decode_worklist_cursor(
        cursor: str,
        organization_id: str,
        filters: dict,
    ) -> tuple[date, str]:
        try:
            if not isinstance(cursor, str) or not cursor or len(cursor) > 1024:
                raise ValueError("Invalid cursor length or type")
            payload_part, signature_part = cursor.split(".")
            alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
            if (
                not payload_part
                or not signature_part
                or any(character not in alphabet for character in payload_part)
                or any(character not in alphabet for character in signature_part)
            ):
                raise ValueError("Invalid cursor encoding")

            payload_raw = base64.b64decode(
                payload_part + ("=" * (-len(payload_part) % 4)),
                altchars=b"-_",
                validate=True,
            )
            supplied_signature = base64.b64decode(
                signature_part + ("=" * (-len(signature_part) % 4)),
                altchars=b"-_",
                validate=True,
            )
            if (
                base64.urlsafe_b64encode(payload_raw).decode("ascii").rstrip("=") != payload_part
                or base64.urlsafe_b64encode(supplied_signature).decode("ascii").rstrip("=") != signature_part
            ):
                raise ValueError("Non-canonical cursor encoding")
            expected_signature = SupplierPaymentService._worklist_cursor_signature(payload_raw)
            if (
                len(supplied_signature) != hashlib.sha256().digest_size
                or not hmac.compare_digest(supplied_signature, expected_signature)
            ):
                raise ValueError("Cursor signature mismatch")

            def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError("Duplicate cursor key")
                    result[key] = value
                return result

            payload = json.loads(payload_raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
            expected_keys = {"version", "organization_id", "filters", "payment_date", "payment_id"}
            if (
                not isinstance(payload, dict)
                or set(payload) != expected_keys
                or type(payload.get("version")) is not int
                or payload["version"] != 2
                or payload.get("organization_id") != organization_id
                or payload.get("filters") != filters
                or not isinstance(payload.get("payment_date"), str)
            ):
                raise ValueError("Cursor scope mismatch")
            payment_date = date.fromisoformat(payload["payment_date"])
            if payment_date.isoformat() != payload["payment_date"]:
                raise ValueError("Non-canonical cursor date")
            payment_id = payload["payment_id"]
            if not isinstance(payment_id, str) or not payment_id or len(payment_id) > 128:
                raise ValueError("Invalid cursor payment id")
            return payment_date, payment_id
        except (binascii.Error, UnicodeDecodeError, ValueError, TypeError, KeyError):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid or incompatible supplier payment cursor",
            ) from None

    async def list_payments(
        self,
        organization_id: str,
        *,
        supplier_id: str | None = None,
        status_filter: SupplierPaymentWorklistStatus | None = None,
        payment_method: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict:
        if start_date is not None and end_date is not None and start_date > end_date:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="start_date must not be after end_date",
            )
        if type(limit) is not int or limit < 1 or limit > 100:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="limit must be an integer between 1 and 100",
            )

        supplier_filter = supplier_id.strip() if supplier_id is not None else None
        if supplier_id is not None and not supplier_filter:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="supplier_id must not be blank",
            )
        method_filter = (
            payment_method.value
            if hasattr(payment_method, "value")
            else payment_method
        )
        filters = self._worklist_cursor_filters(
            supplier_filter,
            status_filter,
            method_filter,
            start_date,
            end_date,
        )

        allocation_summary = (
            select(
                SupplierPaymentAllocation.organization_id.label("organization_id"),
                SupplierPaymentAllocation.payment_id.label("payment_id"),
                func.sum(SupplierPaymentAllocation.amount).label("allocated_amount"),
                func.count(SupplierPaymentAllocation.id).label("allocation_count"),
            )
            .where(SupplierPaymentAllocation.organization_id == organization_id)
            .group_by(
                SupplierPaymentAllocation.organization_id,
                SupplierPaymentAllocation.payment_id,
            )
            .subquery()
        )
        allocated_expr = func.coalesce(
            allocation_summary.c.allocated_amount,
            Decimal("0.00"),
        )
        payment_status_expr = case(
            (SupplierPaymentReversal.id.is_not(None), "REVERSED"),
            (allocated_expr == 0, "UNAPPLIED"),
            (allocated_expr == SupplierPayment.amount, "FULLY_ALLOCATED"),
            else_="PARTIALLY_ALLOCATED",
        )

        statement = (
            select(
                SupplierPayment,
                func.coalesce(SupplierPayment.supplier_code_snapshot, Supplier.code).label("supplier_code"),
                func.coalesce(SupplierPayment.supplier_name_snapshot, Supplier.legal_name).label("supplier_name"),
                case(
                    (SupplierPayment.supplier_code_snapshot.is_not(None), "PAYMENT_SNAPSHOT"),
                    else_="CURRENT_SUPPLIER_MASTER",
                ).label("supplier_identity_source"),
                SupplierPaymentReversal.id,
                SupplierPaymentReversal.reversed_at,
                SupplierPaymentReversal.reason,
                SupplierPaymentReversal.reversed_by,
                allocated_expr.label("allocated_amount"),
                allocation_summary.c.allocation_count,
                payment_status_expr.label("payment_status"),
            )
            .join(
                Supplier,
                and_(
                    Supplier.organization_id == SupplierPayment.organization_id,
                    Supplier.id == SupplierPayment.supplier_id,
                ),
            )
            .outerjoin(
                SupplierPaymentReversal,
                and_(
                    SupplierPaymentReversal.organization_id == SupplierPayment.organization_id,
                    SupplierPaymentReversal.payment_id == SupplierPayment.id,
                ),
            )
            .outerjoin(
                allocation_summary,
                and_(
                    allocation_summary.c.organization_id == SupplierPayment.organization_id,
                    allocation_summary.c.payment_id == SupplierPayment.id,
                ),
            )
            .where(SupplierPayment.organization_id == organization_id)
        )
        if supplier_filter is not None:
            statement = statement.where(SupplierPayment.supplier_id == supplier_filter)
        if method_filter is not None:
            statement = statement.where(SupplierPayment.payment_method == method_filter)
        if start_date is not None:
            statement = statement.where(SupplierPayment.payment_date >= start_date)
        if end_date is not None:
            statement = statement.where(SupplierPayment.payment_date <= end_date)
        if status_filter is not None:
            statement = statement.where(payment_status_expr == status_filter.value)
        if cursor is not None:
            cursor_date, cursor_id = self._decode_worklist_cursor(
                cursor,
                organization_id,
                filters,
            )
            statement = statement.where(
                or_(
                    SupplierPayment.payment_date < cursor_date,
                    and_(
                        SupplierPayment.payment_date == cursor_date,
                        SupplierPayment.id < cursor_id,
                    ),
                )
            )

        statement = statement.order_by(
            desc(SupplierPayment.payment_date),
            desc(SupplierPayment.id),
        ).limit(limit + 1)
        rows = (await self.session.execute(statement)).all()
        has_more = len(rows) > limit
        page_rows = rows[:limit]

        items = []
        for (
            payment,
            supplier_code,
            supplier_name,
            supplier_identity_source,
            reversal_id,
            reversed_at,
            reversal_reason,
            reversed_by,
            allocated_raw,
            count_raw,
            payment_status,
        ) in page_rows:
            historical_allocated = Decimal(allocated_raw or 0).quantize(CENT)
            historical_allocation_count = int(count_raw or 0)
            payment_amount = Decimal(payment.amount).quantize(CENT)
            if historical_allocated > payment_amount:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Supplier payment allocations exceed its recorded amount",
                )

            if reversed_at is not None:
                allocated = Decimal("0.00")
                unapplied = Decimal("0.00")
                allocation_count = 0
                effective_status = "REVERSED"
            else:
                allocated = historical_allocated
                unapplied = (Decimal(payment.amount) - allocated).quantize(CENT)
                allocation_count = historical_allocation_count
                if unapplied < 0:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Supplier payment allocations exceed its recorded amount",
                    )
                effective_status = payment_status

            items.append(
                {
                    "id": payment.id,
                    "organization_id": payment.organization_id,
                    "supplier_id": payment.supplier_id,
                    "supplier_code": supplier_code,
                    "supplier_name": supplier_name,
                    "supplier_identity_source": supplier_identity_source,
                    "payment_reference": payment.payment_reference,
                    "payment_date": payment.payment_date,
                    "currency_code": payment.currency_code,
                    "amount": Decimal(payment.amount).quantize(CENT),
                    "payment_method": payment.payment_method,
                    "notes": payment.notes,
                    "created_by": payment.created_by,
                    "created_at": payment.created_at,
                    "status": effective_status,
                    "allocated_amount": allocated,
                    "unapplied_amount": unapplied,
                    "allocation_count": allocation_count,
                    "active_allocated_amount": allocated,
                    "active_allocation_count": allocation_count,
                    "historical_allocated_amount": historical_allocated,
                    "historical_allocation_count": historical_allocation_count,
                    "reversed_at": reversed_at,
                    "reversal_id": reversal_id,
                    "reversal_reason": reversal_reason,
                    "reversed_by": reversed_by,
                }
            )

        next_cursor = None
        if has_more and page_rows:
            last_payment = page_rows[-1][0]
            next_cursor = self._encode_worklist_cursor(
                organization_id,
                filters,
                last_payment.payment_date,
                last_payment.id,
            )
        return {"items": items, "next_cursor": next_cursor}

    async def record_payment(self, organization_id: str, actor_id: str, data: SupplierPaymentCreate, idempotency_key: str) -> dict:
        key = idempotency_key.strip()
        if not key or len(key) > 128:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid Idempotency-Key")
        existing = await self.session.scalar(
            select(SupplierPayment).where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.idempotency_key == key,
            )
        )
        if existing is not None:
            if not self._same_payment(existing, data):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Idempotency-Key was already used with a different payment")
            return await self._payment_response(organization_id, existing.id)

        await lock_open_fiscal_periods_for_dates(self.session, organization_id, [data.payment_date])
        supplier = await self.supplier_repository.get_for_update(organization_id, data.supplier_id)
        if supplier is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier not found")

        # Serialize same-supplier retries on the supplier row, then re-check
        # the idempotency key under that lock. Without this second read, two
        # concurrent identical requests could turn the retry into a duplicate
        # payment-reference conflict instead of returning the first payment.
        existing = await self.session.scalar(
            select(SupplierPayment).where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.idempotency_key == key,
            )
        )
        if existing is not None:
            if not self._same_payment(existing, data):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key was already used with a different payment",
                )
            return await self._payment_response(organization_id, existing.id)

        if not supplier.is_active:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Supplier is inactive")
        duplicate_reference = await self.session.scalar(
            select(SupplierPayment.id).where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.supplier_id == data.supplier_id,
                SupplierPayment.payment_reference == data.payment_reference,
            )
        )
        if duplicate_reference is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Payment reference already exists for this supplier")

        payment = SupplierPayment(
            organization_id=organization_id,
            supplier_id=data.supplier_id,
            supplier_code_snapshot=supplier.code,
            supplier_name_snapshot=supplier.legal_name,
            payment_reference=data.payment_reference,
            payment_date=data.payment_date,
            currency_code=data.currency_code,
            amount=data.amount,
            payment_method=data.payment_method.value,
            notes=data.notes,
            idempotency_key=key,
            created_by=actor_id,
        )
        self.session.add(payment)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(organization_id=organization_id, actor_id=actor_id, action="SUPPLIER_PAYMENT_RECORDED", request_id=key),
                entity_type="supplier_payment",
                entity_id=payment.id,
                payload={
                    "supplier_id": payment.supplier_id,
                    "supplier_code_snapshot": payment.supplier_code_snapshot,
                    "supplier_name_snapshot": payment.supplier_name_snapshot,
                    "payment_reference": payment.payment_reference,
                    "payment_date": payment.payment_date,
                    "currency_code": payment.currency_code,
                    "amount": payment.amount,
                    "payment_method": payment.payment_method,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            existing = await self.session.scalar(
                select(SupplierPayment).where(
                    SupplierPayment.organization_id == organization_id,
                    SupplierPayment.idempotency_key == key,
                )
            )
            if existing is not None and self._same_payment(existing, data):
                return await self._payment_response(organization_id, existing.id)
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Supplier payment conflicts with existing data") from exc
        except Exception:
            await self.session.rollback()
            raise
        await self.session.refresh(payment)
        return await self._payment_response(organization_id, payment.id)

    async def allocate(self, organization_id: str, actor_id: str, payment_id: str, data: SupplierPaymentAllocationCreate, idempotency_key: str) -> SupplierPaymentAllocation:
        key = idempotency_key.strip()
        if not key or len(key) > 128:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid Idempotency-Key")
        existing = await self.session.scalar(
            select(SupplierPaymentAllocation).where(
                SupplierPaymentAllocation.organization_id == organization_id,
                SupplierPaymentAllocation.idempotency_key == key,
            )
        )
        if existing is not None:
            if not self._same_allocation(existing, payment_id, data):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Idempotency-Key was already used with a different allocation")
            return existing

        payment_snapshot = await self.session.scalar(
            select(SupplierPayment).where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.id == payment_id,
            )
        )
        if payment_snapshot is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier payment not found")
        invoice_snapshot = await self.session.scalar(
            select(SupplierInvoice).where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.id == data.invoice_id,
            )
        )
        if invoice_snapshot is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier invoice not found")

        await lock_open_fiscal_periods_for_dates(
            self.session,
            organization_id,
            [payment_snapshot.payment_date, invoice_snapshot.invoice_date],
        )

        payment = await self.session.scalar(
            select(SupplierPayment).where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.id == payment_id,
            ).with_for_update()
        )
        if payment is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier payment not found")
        if payment.payment_date != payment_snapshot.payment_date:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Supplier payment date changed concurrently; reload the payment and retry",
            )
        existing = await self.session.scalar(
            select(SupplierPaymentAllocation).where(
                SupplierPaymentAllocation.organization_id == organization_id,
                SupplierPaymentAllocation.idempotency_key == key,
            )
        )
        if existing is not None:
            if not self._same_allocation(existing, payment_id, data):
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Idempotency-Key was already used with a different allocation")
            return existing

        reversal = await self.session.scalar(
            select(SupplierPaymentReversal).where(
                SupplierPaymentReversal.organization_id == organization_id,
                SupplierPaymentReversal.payment_id == payment.id,
            )
        )
        if reversal is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Reversed supplier payment cannot be allocated")
        invoice = await self.session.scalar(
            select(SupplierInvoice).where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.id == data.invoice_id,
            ).with_for_update()
        )
        if invoice is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier invoice not found")
        if invoice.invoice_date != invoice_snapshot.invoice_date:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Supplier invoice date changed concurrently; reload the invoice and retry",
            )
        if invoice.status != SupplierInvoiceStatus.APPROVED:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Only approved supplier invoices can receive allocations")
        if invoice.supplier_id != payment.supplier_id:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Payment and invoice suppliers differ")
        if invoice.currency_code != payment.currency_code:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Payment and invoice currencies differ")
        if payment.payment_date < invoice.invoice_date:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Payment date precedes invoice date")

        payment_allocated = Decimal(
            await self.session.scalar(
                select(func.coalesce(func.sum(SupplierPaymentAllocation.amount), 0)).where(
                    SupplierPaymentAllocation.organization_id == organization_id,
                    SupplierPaymentAllocation.payment_id == payment.id,
                )
            ) or 0
        ).quantize(CENT)
        invoice_allocated = Decimal(
            await self.session.scalar(
                select(func.coalesce(func.sum(SupplierPaymentAllocation.amount), 0))
                .select_from(SupplierPaymentAllocation)
                .join(
                    SupplierPayment,
                    and_(
                        SupplierPayment.organization_id == SupplierPaymentAllocation.organization_id,
                        SupplierPayment.id == SupplierPaymentAllocation.payment_id,
                    ),
                )
                .outerjoin(
                    SupplierPaymentReversal,
                    and_(
                        SupplierPaymentReversal.organization_id == SupplierPayment.organization_id,
                        SupplierPaymentReversal.payment_id == SupplierPayment.id,
                    ),
                )
                .where(
                    SupplierPaymentAllocation.organization_id == organization_id,
                    SupplierPaymentAllocation.invoice_id == invoice.id,
                    SupplierPaymentReversal.id.is_(None),
                )
            ) or 0
        ).quantize(CENT)
        if payment_allocated + data.amount > Decimal(payment.amount):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Allocation exceeds remaining payment amount")
        if invoice_allocated + data.amount > Decimal(invoice.total_amount):
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Allocation exceeds invoice outstanding amount")

        allocation = SupplierPaymentAllocation(
            organization_id=organization_id,
            payment_id=payment.id,
            invoice_id=invoice.id,
            supplier_id=invoice.supplier_id,
            amount=data.amount,
            idempotency_key=key,
            created_by=actor_id,
        )
        self.session.add(allocation)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(organization_id=organization_id, actor_id=actor_id, action="SUPPLIER_PAYMENT_ALLOCATED", request_id=key),
                entity_type="supplier_payment_allocation",
                entity_id=allocation.id,
                payload={
                    "payment_id": payment.id,
                    "invoice_id": invoice.id,
                    "supplier_id": invoice.supplier_id,
                    "amount": allocation.amount,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            existing = await self.session.scalar(
                select(SupplierPaymentAllocation).where(
                    SupplierPaymentAllocation.organization_id == organization_id,
                    SupplierPaymentAllocation.idempotency_key == key,
                )
            )
            if existing is not None and self._same_allocation(existing, payment_id, data):
                return existing
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Supplier payment allocation conflicts with existing data") from exc
        except Exception:
            await self.session.rollback()
            raise
        await self.session.refresh(allocation)
        return allocation

    async def reverse(
        self,
        organization_id: str,
        actor_id: str,
        payment_id: str,
        data: SupplierPaymentReverse,
        idempotency_key: str,
    ) -> dict:
        if not isinstance(idempotency_key, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Idempotency-Key must be text",
            )
        key = idempotency_key.strip()
        if not key or len(key) > 128:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Idempotency-Key must contain between 1 and 128 non-whitespace characters",
            )

        payment_snapshot = await self.session.scalar(
            select(SupplierPayment).where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.id == payment_id,
            )
        )
        if payment_snapshot is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier payment not found")
        if payment_snapshot.created_by == actor_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Payment creator cannot reverse the same payment")

        existing_by_key = await self.session.scalar(
            select(SupplierPaymentReversal).where(
                SupplierPaymentReversal.organization_id == organization_id,
                SupplierPaymentReversal.idempotency_key == key,
            )
        )
        if existing_by_key is not None:
            if not self._same_reversal(existing_by_key, payment_id, data):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key was already used with a different supplier payment reversal",
                )
            return await self._payment_response(organization_id, payment_id)

        await lock_open_fiscal_periods_for_dates(
            self.session,
            organization_id,
            [payment_snapshot.payment_date],
        )
        payment = await self.session.scalar(
            select(SupplierPayment).where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.id == payment_id,
            ).with_for_update()
        )
        if payment is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier payment not found")
        if payment.payment_date != payment_snapshot.payment_date:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Supplier payment date changed concurrently; reload the payment and retry",
            )
        if payment.created_by == actor_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Payment creator cannot reverse the same payment")

        existing_by_key = await self.session.scalar(
            select(SupplierPaymentReversal).where(
                SupplierPaymentReversal.organization_id == organization_id,
                SupplierPaymentReversal.idempotency_key == key,
            )
        )
        if existing_by_key is not None:
            if not self._same_reversal(existing_by_key, payment_id, data):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key was already used with a different supplier payment reversal",
                )
            return await self._payment_response(organization_id, payment_id)

        latest_reconciliation_events = self._latest_reconciliation_events(organization_id)
        active_reconciliation = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent.id)
            .join(
                latest_reconciliation_events,
                and_(
                    latest_reconciliation_events.c.organization_id
                    == SupplierPaymentBankReconciliationEvent.organization_id,
                    latest_reconciliation_events.c.bank_transaction_id
                    == SupplierPaymentBankReconciliationEvent.bank_transaction_id,
                    latest_reconciliation_events.c.event_sequence
                    == SupplierPaymentBankReconciliationEvent.event_sequence,
                ),
            )
            .where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.supplier_payment_id == payment_id,
                SupplierPaymentBankReconciliationEvent.event_type.in_(("PROPOSED", "CONFIRMED")),
            )
            .limit(1)
        )
        if active_reconciliation is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Reverse the active supplier bank reconciliation before reversing the payment",
            )

        existing_for_payment = await self.session.scalar(
            select(SupplierPaymentReversal).where(
                SupplierPaymentReversal.organization_id == organization_id,
                SupplierPaymentReversal.payment_id == payment_id,
            )
        )
        if existing_for_payment is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Supplier payment is already reversed")

        reversal = SupplierPaymentReversal(
            organization_id=organization_id,
            payment_id=payment_id,
            idempotency_key=key,
            reason=data.reason,
            reversed_by=actor_id,
            reversed_at=datetime.now(timezone.utc),
        )
        self.session.add(reversal)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="SUPPLIER_PAYMENT_REVERSED",
                    request_id=key,
                ),
                entity_type="supplier_payment",
                entity_id=payment_id,
                payload={
                    "payment_reference": payment.payment_reference,
                    "reason": reversal.reason,
                    "reversed_at": reversal.reversed_at,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            existing = await self.session.scalar(
                select(SupplierPaymentReversal).where(
                    SupplierPaymentReversal.organization_id == organization_id,
                    SupplierPaymentReversal.idempotency_key == key,
                )
            )
            if existing is not None and self._same_reversal(existing, payment_id, data):
                return await self._payment_response(organization_id, payment_id)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Supplier payment reversal conflicts with existing data",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise
        return await self._payment_response(organization_id, payment_id)
