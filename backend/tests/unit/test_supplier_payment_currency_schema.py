from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.supplier_payment import SupplierPaymentCreate


def _payment_payload(currency_code):
    return {
        "supplier_id": "supplier-1",
        "payment_reference": "PAY-1",
        "payment_date": date(2026, 12, 9),
        "currency_code": currency_code,
        "amount": Decimal("100.00"),
        "payment_method": "BANK_TRANSFER",
    }


@pytest.mark.parametrize("currency_code", [b"XAF", 123, True, None])
def test_supplier_payment_create_rejects_non_string_currency(currency_code):
    with pytest.raises(ValidationError, match="Currency code must be a string"):
        SupplierPaymentCreate.model_validate(_payment_payload(currency_code))


@pytest.mark.parametrize("currency_code", ["", "XA", "XAF1", "€AF", "ＡＢＣ"])
def test_supplier_payment_create_rejects_malformed_currency(currency_code):
    with pytest.raises(ValidationError, match="three-letter ASCII code"):
        SupplierPaymentCreate.model_validate(_payment_payload(currency_code))


def test_supplier_payment_create_normalizes_currency_code():
    result = SupplierPaymentCreate.model_validate(_payment_payload(" xaf "))
    assert result.currency_code == "XAF"
