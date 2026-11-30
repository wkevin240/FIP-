from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.models.supplier_invoice import SupplierInvoiceStatus
from app.schemas.supplier_invoice_accounting_coding import (
    SupplierInvoiceAccountingCodingCreate,
)
from app.services.supplier_invoice_accounting_coding_service import (
    SupplierInvoiceAccountingCodingService,
)


class FakeScalars:
    def __init__(self, values):
        self.values = values

    def __iter__(self):
        return iter(self.values)


class FakeSession:
    def __init__(self, scalar_values=(), scalar_rows=()):
        self.scalar = AsyncMock(side_effect=list(scalar_values))
        self.scalars = AsyncMock(return_value=FakeScalars(scalar_rows))
        self.add = Mock()
        self.flush = AsyncMock()
        self.commit = AsyncMock()
        self.rollback = AsyncMock()


def _invoice():
    return SimpleNamespace(
        id="invoice-1",
        organization_id="org-1",
        supplier_id="supplier-1",
        status=SupplierInvoiceStatus.APPROVED,
        created_by="invoice-creator",
        approved_by="invoice-approver",
        currency_code="XAF",
        subtotal=Decimal("100.00"),
        tax_amount=Decimal("18.00"),
        total_amount=Decimal("118.00"),
    )


def _accounts():
    return [
        SimpleNamespace(id="payable-1", is_active=True, account_type="PAYABLE_BUCKET"),
        SimpleNamespace(id="expense-1", is_active=True, account_type="OPERATING_BUCKET"),
        SimpleNamespace(id="tax-1", is_active=True, account_type="TAX_BUCKET"),
    ]


def _data():
    return SupplierInvoiceAccountingCodingCreate(
        payable_account_id="payable-1",
        tax_component_account_id="tax-1",
        debit_allocations=[
            {"account_id": "expense-1", "amount": "100.00", "description": "Invoice subtotal"}
        ],
    )


@pytest.mark.asyncio
async def test_create_coding_persists_explicit_accounts_and_audit_event() -> None:
    invoice = _invoice()
    supplier = SimpleNamespace(is_active=True)
    organization = SimpleNamespace(functional_currency_code="XAF")
    session = FakeSession(
        scalar_values=[invoice, supplier, organization, None, None, 0],
        scalar_rows=_accounts(),
    )
    service = SupplierInvoiceAccountingCodingService(session)
    service.audit_repository.append = AsyncMock()

    coding = await service.create_coding(
        "org-1",
        "coding-creator",
        "invoice-1",
        "idempotency-1",
        _data(),
    )

    assert coding.status == "DRAFT"
    assert coding.currency_code_snapshot == "XAF"
    assert coding.subtotal_snapshot == Decimal("100.00")
    assert coding.tax_amount_snapshot == Decimal("18.00")
    assert coding.total_amount_snapshot == Decimal("118.00")
    assert coding.payable_account_id == "payable-1"
    assert coding.tax_component_account_id == "tax-1"
    assert len(coding.lines) == 1
    assert coding.lines[0].account_id == "expense-1"
    assert coding.lines[0].amount == Decimal("100.00")
    session.commit.assert_awaited_once()
    service.audit_repository.append.assert_awaited_once()
    assert service.audit_repository.append.await_args.args[0].action == (
        "SUPPLIER_INVOICE_ACCOUNTING_CODING_CREATED"
    )


@pytest.mark.asyncio
async def test_create_coding_rejects_creator_or_approver_reusing_own_invoice() -> None:
    invoice = _invoice()
    session = FakeSession(scalar_values=[invoice, SimpleNamespace(is_active=True)])
    service = SupplierInvoiceAccountingCodingService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.create_coding(
            "org-1",
            "invoice-approver",
            "invoice-1",
            "idempotency-1",
            _data(),
        )

    assert exc_info.value.status_code == 403
    session.commit.assert_not_awaited()


@pytest.mark.parametrize("functional_currency", [None, "EUR"])
@pytest.mark.asyncio
async def test_create_coding_fails_closed_when_functional_currency_is_missing_or_different(
    functional_currency: str | None,
) -> None:
    invoice = _invoice()
    supplier = SimpleNamespace(is_active=True)
    organization = SimpleNamespace(functional_currency_code=functional_currency)
    session = FakeSession(scalar_values=[invoice, supplier, organization])
    service = SupplierInvoiceAccountingCodingService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.create_coding(
            "org-1",
            "coding-creator",
            "invoice-1",
            "idempotency-1",
            _data(),
        )

    assert exc_info.value.status_code == 409
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_coding_requires_exact_subtotal_allocation() -> None:
    invoice = _invoice()
    supplier = SimpleNamespace(is_active=True)
    organization = SimpleNamespace(functional_currency_code="XAF")
    session = FakeSession(
        scalar_values=[invoice, supplier, organization, None, None, 0],
        scalar_rows=_accounts(),
    )
    service = SupplierInvoiceAccountingCodingService(session)
    data = SupplierInvoiceAccountingCodingCreate(
        payable_account_id="payable-1",
        tax_component_account_id="tax-1",
        debit_allocations=[
            {"account_id": "expense-1", "amount": "99.99"}
        ],
    )

    with pytest.raises(HTTPException) as exc_info:
        await service.create_coding(
            "org-1",
            "coding-creator",
            "invoice-1",
            "idempotency-1",
            data,
        )

    assert exc_info.value.status_code == 422
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_decision_requires_a_different_reviewer_and_revalidates_snapshot() -> None:
    invoice = _invoice()
    supplier = SimpleNamespace(is_active=True)
    coding = SimpleNamespace(
        id="coding-1",
        organization_id="org-1",
        invoice_id="invoice-1",
        version=1,
        status="DRAFT",
        currency_code_snapshot="XAF",
        subtotal_snapshot=Decimal("100.00"),
        tax_amount_snapshot=Decimal("18.00"),
        total_amount_snapshot=Decimal("118.00"),
        payable_account_id="payable-1",
        tax_component_account_id="tax-1",
        created_by="coding-creator",
        decided_by=None,
        decided_at=None,
        decision_reason=None,
        lines=[
            SimpleNamespace(
                line_number=1,
                account_id="expense-1",
                amount=Decimal("100.00"),
                description="Invoice subtotal",
            )
        ],
    )
    organization = SimpleNamespace(functional_currency_code="XAF")
    session = FakeSession(
        scalar_values=[invoice, supplier, coding, organization],
        scalar_rows=_accounts(),
    )
    service = SupplierInvoiceAccountingCodingService(session)
    service.audit_repository.append = AsyncMock()

    result = await service.decide_coding(
        "org-1",
        "coding-reviewer",
        "invoice-1",
        "coding-1",
        approve=True,
    )

    assert result.status == "APPROVED"
    assert result.decided_by == "coding-reviewer"
    assert result.decided_at is not None
    session.commit.assert_awaited_once()
    service.audit_repository.append.assert_awaited_once()
    assert service.audit_repository.append.await_args.args[0].action == (
        "SUPPLIER_INVOICE_ACCOUNTING_CODING_APPROVED"
    )


@pytest.mark.asyncio
async def test_rejection_requires_a_nonblank_reason() -> None:
    invoice = _invoice()
    supplier = SimpleNamespace(is_active=True)
    coding = SimpleNamespace(
        id="coding-1",
        status="DRAFT",
        created_by="coding-creator",
    )
    session = FakeSession(scalar_values=[invoice, supplier, coding])
    service = SupplierInvoiceAccountingCodingService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.decide_coding(
            "org-1",
            "coding-reviewer",
            "invoice-1",
            "coding-1",
            approve=False,
            reason="   ",
        )

    assert exc_info.value.status_code == 422
    session.commit.assert_not_awaited()



@pytest.mark.asyncio
async def test_exact_idempotent_coding_retry_returns_existing_record_without_new_audit() -> None:
    invoice = _invoice()
    supplier = SimpleNamespace(is_active=True)
    organization = SimpleNamespace(functional_currency_code="XAF")
    data = _data()
    request_hash = SupplierInvoiceAccountingCodingService._request_hash("invoice-1", data)
    existing = SimpleNamespace(
        invoice_id="invoice-1",
        request_hash=request_hash,
        status="DRAFT",
        lines=[],
    )
    session = FakeSession(
        scalar_values=[invoice, supplier, organization, existing],
    )
    service = SupplierInvoiceAccountingCodingService(session)
    service.audit_repository.append = AsyncMock()

    result = await service.create_coding(
        "org-1",
        "coding-creator",
        "invoice-1",
        "idempotency-1",
        data,
    )

    assert result is existing
    session.commit.assert_not_awaited()
    service.audit_repository.append.assert_not_awaited()


@pytest.mark.asyncio
async def test_idempotency_key_reuse_with_different_payload_is_a_conflict() -> None:
    invoice = _invoice()
    supplier = SimpleNamespace(is_active=True)
    organization = SimpleNamespace(functional_currency_code="XAF")
    existing = SimpleNamespace(
        invoice_id="invoice-1",
        request_hash="b" * 64,
        status="DRAFT",
        lines=[],
    )
    session = FakeSession(
        scalar_values=[invoice, supplier, organization, existing],
    )
    service = SupplierInvoiceAccountingCodingService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.create_coding(
            "org-1",
            "coding-creator",
            "invoice-1",
            "idempotency-1",
            _data(),
        )

    assert exc_info.value.status_code == 409
    session.commit.assert_not_awaited()
