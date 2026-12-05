from datetime import date
from decimal import Decimal

import pytest

from app.services.supplier_invoice_service import SupplierInvoiceService


@pytest.mark.asyncio
async def test_approved_exposure_aging_uses_tenant_scoped_repository_aggregates() -> None:
    as_of = date(2026, 9, 16)
    aggregates = [
        {
            "supplier_id": "supplier-1",
            "supplier_name": "Supplier One",
            "currency_code": "XAF",
            "current_amount": Decimal("75.00"),
            "overdue_1_30_amount": Decimal("50.25"),
            "overdue_31_60_amount": Decimal("0.00"),
            "overdue_61_90_amount": Decimal("0.00"),
            "overdue_90_plus_amount": Decimal("0.00"),
            "overallocated_invoice_count": 0,
        },
        {
            "supplier_id": "supplier-1",
            "supplier_name": "Supplier One",
            "currency_code": "USD",
            "current_amount": Decimal("0.00"),
            "overdue_1_30_amount": Decimal("0.00"),
            "overdue_31_60_amount": Decimal("10.00"),
            "overdue_61_90_amount": Decimal("0.00"),
            "overdue_90_plus_amount": Decimal("0.00"),
            "overallocated_invoice_count": 0,
        },
    ]

    class FakeRepository:
        async def aggregate_approved_exposure_aging(self, organization_id: str, as_of_date: date):
            assert organization_id == "org-1"
            assert as_of_date == as_of
            return aggregates

    service = SupplierInvoiceService.__new__(SupplierInvoiceService)
    service.repository = FakeRepository()

    rows = await service.approved_exposure_aging("org-1", as_of)

    assert [(row["supplier_id"], row["currency_code"]) for row in rows] == [
        ("supplier-1", "XAF"), ("supplier-1", "USD")
    ]
    assert rows[0]["total_amount"] == Decimal("125.25")
    assert rows[1]["total_amount"] == Decimal("10.00")


@pytest.mark.asyncio
async def test_approved_exposure_aging_rejects_overallocated_invoice_group() -> None:
    class FakeRepository:
        async def aggregate_approved_exposure_aging(self, organization_id: str, as_of_date: date):
            return [{
                "supplier_id": "supplier-1",
                "supplier_name": "Supplier One",
                "currency_code": "XAF",
                "current_amount": Decimal("-0.01"),
                "overdue_1_30_amount": Decimal("0.00"),
                "overdue_31_60_amount": Decimal("0.00"),
                "overdue_61_90_amount": Decimal("0.00"),
                "overdue_90_plus_amount": Decimal("0.00"),
                "overallocated_invoice_count": 1,
            }]

    service = SupplierInvoiceService.__new__(SupplierInvoiceService)
    service.repository = FakeRepository()
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as error:
        await service.approved_exposure_aging("org-1", date(2026, 9, 16))
    assert error.value.status_code == 409
