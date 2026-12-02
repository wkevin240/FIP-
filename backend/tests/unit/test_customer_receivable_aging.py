from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services.invoicing.customer_invoice_service import CustomerInvoiceService


def _invoice(
    invoice_id: str,
    customer_id: str,
    customer_name: str,
    currency: str,
    due_date: date,
    total: str,
):
    return SimpleNamespace(
        id=invoice_id,
        customer_id=customer_id,
        customer=SimpleNamespace(legal_name=customer_name),
        currency_code=currency,
        due_date=due_date,
        total_amount=Decimal(total),
    )


class _Repository:
    def __init__(self, rows):
        self.rows = rows

    async def list_issued_for_exposure(self, organization_id: str):
        assert organization_id == "org-1"
        return self.rows


@pytest.mark.asyncio
async def test_receivables_aging_nets_active_allocations_and_separates_currencies():
    service = CustomerInvoiceService.__new__(CustomerInvoiceService)
    service.repository = _Repository([
        (_invoice("i-1", "c-1", "Customer One", "XAF", date(2026, 11, 30), "100.00"), Decimal("25.00")),
        (_invoice("i-2", "c-1", "Customer One", "XAF", date(2026, 10, 1), "80.00"), Decimal("0.00")),
        (_invoice("i-3", "c-1", "Customer One", "USD", date(2026, 11, 30), "10.00"), Decimal("0.00")),
        (_invoice("i-4", "c-2", "Customer Two", "XAF", date(2026, 11, 30), "50.00"), Decimal("50.00")),
    ])

    rows = await service.approved_exposure_aging("org-1", date(2026, 12, 1))

    assert [(row["customer_id"], row["currency_code"]) for row in rows] == [
        ("c-1", "USD"), ("c-1", "XAF")
    ]
    xaf = rows[1]
    assert xaf["current_amount"] == Decimal("0.00")
    assert xaf["overdue_1_30_amount"] == Decimal("75.00")
    assert xaf["overdue_61_90_amount"] == Decimal("80.00")
    assert xaf["total_amount"] == Decimal("155.00")
    assert rows[0]["total_amount"] == Decimal("10.00")


@pytest.mark.asyncio
async def test_receivables_aging_rejects_allocations_above_invoice_total():
    service = CustomerInvoiceService.__new__(CustomerInvoiceService)
    service.repository = _Repository([
        (_invoice("i-1", "c-1", "Customer One", "XAF", date(2026, 12, 1), "100.00"), Decimal("100.01")),
    ])

    with pytest.raises(HTTPException) as error:
        await service.approved_exposure_aging("org-1", date(2026, 12, 1))

    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_receivables_aging_excludes_fully_allocated_invoices():
    service = CustomerInvoiceService.__new__(CustomerInvoiceService)
    service.repository = _Repository([
        (_invoice("i-1", "c-1", "Customer One", "XAF", date(2026, 12, 1), "100.00"), Decimal("100.00")),
    ])

    assert await service.approved_exposure_aging("org-1", date(2026, 12, 1)) == []

@pytest.mark.asyncio
async def test_receivables_aging_respects_every_due_date_bucket_boundary():
    as_of = date(2026, 12, 1)
    due_dates = [
        (date(2026, 12, 1), "current_amount"),
        (date(2026, 11, 30), "overdue_1_30_amount"),
        (date(2026, 11, 1), "overdue_1_30_amount"),
        (date(2026, 10, 31), "overdue_31_60_amount"),
        (date(2026, 10, 2), "overdue_31_60_amount"),
        (date(2026, 10, 1), "overdue_61_90_amount"),
        (date(2026, 9, 2), "overdue_61_90_amount"),
        (date(2026, 9, 1), "overdue_90_plus_amount"),
    ]
    service = CustomerInvoiceService.__new__(CustomerInvoiceService)
    service.repository = _Repository([
        (
            _invoice(
                f"invoice-{index}",
                "customer-1",
                "Customer One",
                "XAF",
                due_date,
                "1.00",
            ),
            Decimal("0.00"),
        )
        for index, (due_date, _bucket) in enumerate(due_dates)
    ])

    rows = await service.approved_exposure_aging("org-1", as_of)

    assert len(rows) == 1
    row = rows[0]
    expected = {
        "current_amount": Decimal("1.00"),
        "overdue_1_30_amount": Decimal("2.00"),
        "overdue_31_60_amount": Decimal("2.00"),
        "overdue_61_90_amount": Decimal("2.00"),
        "overdue_90_plus_amount": Decimal("1.00"),
        "total_amount": Decimal("8.00"),
    }
    assert {key: row[key] for key in expected} == expected
