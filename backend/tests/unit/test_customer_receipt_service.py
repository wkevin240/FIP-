from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.core.enums.accounting import FiscalPeriodStatus
from app.models.customer_invoice import CustomerInvoiceStatus
from app.schemas.invoicing.customer_receipt import (
    CustomerReceiptAllocationCreate,
    CustomerReceiptAllocationReversalCreate,
    CustomerReceiptCreate,
)
from app.services.invoicing.customer_receipt_service import CustomerReceiptService


def receipt_entity(**overrides):
    values = {
        "id": "receipt-1",
        "organization_id": "org-1",
        "customer_id": "customer-1",
        "receipt_number": "RCPT-001",
        "receipt_date": date(2026, 11, 20),
        "currency_code": "XAF",
        "amount": Decimal("100.00"),
        "created_by": "cashier-1",
        "created_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def invoice_entity(**overrides):
    values = {
        "id": "invoice-1",
        "organization_id": "org-1",
        "customer_id": "customer-1",
        "currency_code": "XAF",
        "total_amount": Decimal("119.25"),
        "status": CustomerInvoiceStatus.ISSUED,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def make_service(
    *,
    receipt=None,
    invoice=None,
    customer=None,
    existing=None,
    receipt_allocated=Decimal("0.00"),
    invoice_allocated=Decimal("0.00"),
):
    service = CustomerReceiptService.__new__(CustomerReceiptService)
    service.session = SimpleNamespace(
        scalar=AsyncMock(return_value=customer),
        flush=AsyncMock(),
        refresh=AsyncMock(),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )
    service.repository = SimpleNamespace(
        get_receipt=AsyncMock(return_value=receipt),
        get_receipt_for_update=AsyncMock(return_value=receipt),
        get_invoice_for_update=AsyncMock(return_value=invoice),
        get_allocation_by_key=AsyncMock(return_value=existing),
        get_allocation_for_receipt=AsyncMock(return_value=None),
        get_allocation_for_receipt_for_update=AsyncMock(return_value=None),
        get_reversal_by_allocation=AsyncMock(return_value=None),
        list_reversals_for_receipt=AsyncMock(return_value=[]),
        sum_allocated_for_receipt=AsyncMock(return_value=receipt_allocated),
        sum_allocated_for_invoice=AsyncMock(return_value=invoice_allocated),
        list_with_allocated=AsyncMock(return_value=[]),
        list_allocations_for_receipt=AsyncMock(return_value=[]),
        add_receipt=Mock(),
        add_allocation=Mock(),
        add_reversal=Mock(),
    )
    service.audit_repository = SimpleNamespace(append=AsyncMock())
    return service


def valid_receipt():
    return CustomerReceiptCreate(
        customer_id="customer-1",
        receipt_number="RCPT-001",
        receipt_date=date(2026, 11, 20),
        currency_code="XAF",
        amount=Decimal("100.00"),
    )


def valid_allocation(**overrides):
    values = {
        "invoice_id": "invoice-1",
        "amount": Decimal("30.00"),
        "idempotency_key": "alloc-1",
    }
    values.update(overrides)
    return CustomerReceiptAllocationCreate(**values)


@pytest.mark.asyncio
async def test_create_records_tenant_scoped_receipt_and_audit():
    service = make_service(customer=SimpleNamespace(is_active=False))
    service.session.scalar.side_effect = [FiscalPeriodStatus.OPEN, SimpleNamespace(is_active=False)]
    result = await service.create("org-1", "cashier-1", valid_receipt())

    assert result["organization_id"] == "org-1"
    assert result["customer_id"] == "customer-1"
    assert result["amount"] == Decimal("100.00")
    assert result["allocated_amount"] == Decimal("0.00")
    assert result["unapplied_amount"] == Decimal("100.00")
    assert result["allocation_status"] == "UNAPPLIED"
    service.repository.add_receipt.assert_called_once()
    service.audit_repository.append.assert_awaited_once()
    service.session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_rejects_customer_outside_tenant():
    service = make_service(customer=None)
    with pytest.raises(HTTPException) as error:
        await service.create("org-1", "cashier-1", valid_receipt())
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_allocation_rejects_draft_invoice():
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity(status=CustomerInvoiceStatus.DRAFT))
    with pytest.raises(HTTPException) as error:
        await service.allocate("org-1", "cashier-2", "receipt-1", valid_allocation())
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_allocation_rejects_different_customer():
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity(customer_id="customer-2"))
    with pytest.raises(HTTPException) as error:
        await service.allocate("org-1", "cashier-2", "receipt-1", valid_allocation())
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_allocation_rejects_currency_mismatch():
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity(currency_code="USD"))
    with pytest.raises(HTTPException) as error:
        await service.allocate("org-1", "cashier-2", "receipt-1", valid_allocation())
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_allocation_rejects_amount_above_unapplied_receipt():
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity())
    with pytest.raises(HTTPException) as error:
        await service.allocate(
            "org-1",
            "cashier-2",
            "receipt-1",
            valid_allocation(amount=Decimal("100.01")),
        )
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_allocation_rejects_amount_above_invoice_outstanding():
    service = make_service(
        receipt=receipt_entity(amount=Decimal("200.00")),
        invoice=invoice_entity(total_amount=Decimal("119.25")),
    )
    with pytest.raises(HTTPException) as error:
        await service.allocate(
            "org-1",
            "cashier-2",
            "receipt-1",
            valid_allocation(amount=Decimal("120.00")),
        )
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_allocation_respects_existing_invoice_allocations():
    service = make_service(
        receipt=receipt_entity(),
        invoice=invoice_entity(),
        invoice_allocated=Decimal("110.00"),
    )
    with pytest.raises(HTTPException) as error:
        await service.allocate(
            "org-1",
            "cashier-2",
            "receipt-1",
            valid_allocation(amount=Decimal("10.00")),
        )
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_allocation_is_idempotent_and_audited():
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity())
    result = await service.allocate("org-1", "cashier-2", "receipt-1", valid_allocation())

    assert result.amount == Decimal("30.00")
    assert result.idempotency_key == "alloc-1"
    service.repository.add_allocation.assert_called_once()
    service.audit_repository.append.assert_awaited_once()
    service.session.commit.assert_awaited_once()
    assert service.repository.get_allocation_by_key.await_count == 2


@pytest.mark.asyncio
async def test_allocation_retry_returns_existing_record_without_duplicate_audit():
    request_hash = CustomerReceiptService._allocation_hash(
        "org-1", "receipt-1", "invoice-1", Decimal("30.00")
    )
    existing = SimpleNamespace(idempotency_hash=request_hash)
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity(), existing=existing)

    result = await service.allocate("org-1", "cashier-2", "receipt-1", valid_allocation())

    assert result is existing
    service.repository.add_allocation.assert_not_called()
    service.audit_repository.append.assert_not_awaited()
    service.session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_idempotency_key_cannot_be_reused_for_different_allocation():
    existing = SimpleNamespace(idempotency_hash="f" * 64)
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity(), existing=existing)

    with pytest.raises(HTTPException) as error:
        await service.allocate("org-1", "cashier-2", "receipt-1", valid_allocation())

    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_receipt_detail_derives_partial_allocation_state():
    service = make_service(
        receipt=receipt_entity(),
        receipt_allocated=Decimal("35.00"),
    )

    result = await service.get("org-1", "receipt-1")

    assert result["allocated_amount"] == Decimal("35.00")
    assert result["unapplied_amount"] == Decimal("65.00")
    assert result["allocation_status"] == "PARTIALLY_APPLIED"


@pytest.mark.asyncio
async def test_allocation_reversal_records_full_amount_and_audit_reason():
    allocation = SimpleNamespace(
        id="allocation-1",
        invoice_id="invoice-1",
        customer_id="customer-1",
        amount=Decimal("30.00"),
        allocated_by="cashier-1",
    )
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity())
    service.repository.get_allocation_for_receipt = AsyncMock(return_value=allocation)
    service.repository.get_allocation_for_receipt_for_update = AsyncMock(return_value=allocation)

    result = await service.reverse_allocation(
        "org-1",
        "manager-2",
        "receipt-1",
        "allocation-1",
        CustomerReceiptAllocationReversalCreate(reason="  Wrong invoice selected  "),
    )

    assert result.amount == Decimal("30.00")
    assert result.reason == "Wrong invoice selected"
    assert result.reversed_by == "manager-2"
    service.repository.get_receipt_for_update.assert_awaited_once_with("org-1", "receipt-1")
    service.repository.get_invoice_for_update.assert_awaited_once_with("org-1", "invoice-1")
    service.repository.get_allocation_for_receipt_for_update.assert_awaited_once_with(
        "org-1", "receipt-1", "allocation-1"
    )
    service.repository.add_reversal.assert_called_once()
    service.audit_repository.append.assert_awaited_once()
    assert service.audit_repository.append.await_args.args[0].action == "CUSTOMER_RECEIPT_ALLOCATION_REVERSED"
    service.session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_allocation_reversal_rejects_unknown_tenant_scoped_allocation():
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity())

    with pytest.raises(HTTPException) as error:
        await service.reverse_allocation(
            "org-1",
            "manager-2",
            "receipt-1",
            "allocation-outside-tenant",
            CustomerReceiptAllocationReversalCreate(reason="Correction"),
        )

    assert error.value.status_code == 404
    service.repository.get_receipt_for_update.assert_not_awaited()
    service.repository.add_reversal.assert_not_called()
    service.audit_repository.append.assert_not_awaited()


@pytest.mark.asyncio
async def test_allocation_reversal_rejects_second_reversal():
    allocation = SimpleNamespace(
        id="allocation-1",
        invoice_id="invoice-1",
        customer_id="customer-1",
        amount=Decimal("30.00"),
        allocated_by="cashier-1",
    )
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity())
    service.repository.get_allocation_for_receipt = AsyncMock(return_value=allocation)
    service.repository.get_allocation_for_receipt_for_update = AsyncMock(return_value=allocation)
    service.repository.get_reversal_by_allocation = AsyncMock(return_value=SimpleNamespace(id="reversal-1"))

    with pytest.raises(HTTPException) as error:
        await service.reverse_allocation(
            "org-1",
            "manager-2",
            "receipt-1",
            "allocation-1",
            CustomerReceiptAllocationReversalCreate(reason="Correction"),
        )

    assert error.value.status_code == 409
    service.repository.add_reversal.assert_not_called()
    service.audit_repository.append.assert_not_awaited()
    service.session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_receipt_detail_includes_immutable_reversal_history():
    reversal = SimpleNamespace(id="reversal-1", allocation_id="allocation-1")
    service = make_service(receipt=receipt_entity())
    service.repository.list_reversals_for_receipt = AsyncMock(return_value=[reversal])

    result = await service.get("org-1", "receipt-1")

    assert result["reversals"] == [reversal]

@pytest.mark.asyncio
async def test_allocation_creator_cannot_reverse_own_allocation():
    allocation = SimpleNamespace(
        id="allocation-1",
        invoice_id="invoice-1",
        customer_id="customer-1",
        amount=Decimal("30.00"),
        allocated_by="cashier-2",
    )
    service = make_service(receipt=receipt_entity(), invoice=invoice_entity())
    service.repository.get_allocation_for_receipt = AsyncMock(return_value=allocation)
    service.repository.get_allocation_for_receipt_for_update = AsyncMock(return_value=allocation)

    with pytest.raises(HTTPException) as error:
        await service.reverse_allocation(
            "org-1",
            "cashier-2",
            "receipt-1",
            "allocation-1",
            CustomerReceiptAllocationReversalCreate(reason="Correction"),
        )

    assert error.value.status_code == 403
    service.repository.add_reversal.assert_not_called()
    service.audit_repository.append.assert_not_awaited()
    service.session.commit.assert_not_awaited()
