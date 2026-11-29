from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.supplier_payment import SupplierPaymentAllocationCreate, SupplierPaymentCreate, SupplierPaymentReverse


def _payload(**overrides):
    data = {
        "supplier_id": " supplier-1 ",
        "payment_reference": " TRF-001 ",
        "payment_date": "2026-11-29",
        "currency_code": " xaf ",
        "amount": "125.50",
        "payment_method": "BANK_TRANSFER",
        "notes": " transfer ",
    }
    data.update(overrides)
    return data


def test_supplier_payment_schema_normalizes_reference_currency_and_notes():
    payment = SupplierPaymentCreate(**_payload())
    assert payment.supplier_id == "supplier-1"
    assert payment.payment_reference == "TRF-001"
    assert payment.currency_code == "XAF"
    assert payment.notes == "transfer"
    assert payment.amount == Decimal("125.50")


@pytest.mark.parametrize("currency", ["ÉUR", "US1", "EURO", ""])
def test_supplier_payment_schema_rejects_noncanonical_currency(currency):
    with pytest.raises(ValidationError):
        SupplierPaymentCreate(**_payload(currency_code=currency))


def test_supplier_payment_schema_rejects_zero_or_excess_precision():
    with pytest.raises(ValidationError):
        SupplierPaymentCreate(**_payload(amount="0.00"))
    with pytest.raises(ValidationError):
        SupplierPaymentCreate(**_payload(amount="1.001"))


def test_allocation_schema_requires_positive_amount_and_invoice():
    with pytest.raises(ValidationError):
        SupplierPaymentAllocationCreate(invoice_id="invoice-1", amount="0")
    with pytest.raises(ValidationError):
        SupplierPaymentAllocationCreate(invoice_id=" ", amount="1.00")


def test_reversal_schema_requires_nonblank_reason():
    with pytest.raises(ValidationError):
        SupplierPaymentReverse(reason="   ")
    assert SupplierPaymentReverse(reason=" duplicate transfer ").reason == "duplicate transfer"
