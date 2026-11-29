from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.invoicing.customer_receipt import (
    CustomerReceiptAllocationCreate,
    CustomerReceiptAllocationReversalCreate,
    CustomerReceiptCreate,
)


def test_receipt_normalizes_currency_and_required_text():
    receipt = CustomerReceiptCreate(
        customer_id=" customer-1 ",
        receipt_number=" RCPT-001 ",
        receipt_date=date(2026, 11, 29),
        currency_code=" xaf ",
        amount=Decimal("125.00"),
    )
    assert receipt.customer_id == "customer-1"
    assert receipt.receipt_number == "RCPT-001"
    assert receipt.currency_code == "XAF"


@pytest.mark.parametrize(
    "changes",
    [
        {"amount": Decimal("0.00")},
        {"amount": Decimal("-0.01")},
        {"amount": Decimal("1.001")},
        {"currency_code": "€AF"},
        {"currency_code": "XA"},
        {"receipt_number": " "},
    ],
)
def test_receipt_rejects_invalid_source_values(changes):
    data = {
        "customer_id": "customer-1",
        "receipt_number": "RCPT-001",
        "receipt_date": date(2026, 11, 29),
        "currency_code": "XAF",
        "amount": Decimal("125.00"),
    }
    data.update(changes)
    with pytest.raises(ValidationError):
        CustomerReceiptCreate(**data)


def test_receipt_rejects_caller_controlled_allocation_state():
    with pytest.raises(ValidationError):
        CustomerReceiptCreate(
            customer_id="customer-1",
            receipt_number="RCPT-001",
            receipt_date=date(2026, 11, 29),
            currency_code="XAF",
            amount=Decimal("125.00"),
            allocation_status="FULLY_APPLIED",
        )


def test_allocation_requires_positive_amount_and_idempotency_key():
    allocation = CustomerReceiptAllocationCreate(
        invoice_id=" invoice-1 ",
        amount=Decimal("25.00"),
        idempotency_key=" allocation-1 ",
    )
    assert allocation.invoice_id == "invoice-1"
    assert allocation.idempotency_key == "allocation-1"

    with pytest.raises(ValidationError):
        CustomerReceiptAllocationCreate(
            invoice_id="invoice-1",
            amount=Decimal("0.00"),
            idempotency_key="allocation-1",
        )
    with pytest.raises(ValidationError):
        CustomerReceiptAllocationCreate(
            invoice_id="invoice-1",
            amount=Decimal("25.00"),
            idempotency_key=" ",
        )


def test_allocation_reversal_requires_a_nonblank_reason():
    reversal = CustomerReceiptAllocationReversalCreate(reason="  Duplicate allocation  ")
    assert reversal.reason == "Duplicate allocation"

    with pytest.raises(ValidationError):
        CustomerReceiptAllocationReversalCreate(reason="   ")

    with pytest.raises(ValidationError):
        CustomerReceiptAllocationReversalCreate(reason="Correction", allocation_id="caller-controlled")
