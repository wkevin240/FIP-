from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.dialects import postgresql

from app.repositories.invoicing.customer_invoice_repository import CustomerInvoiceRepository
from app.repositories.invoicing.customer_receipt_repository import CustomerReceiptRepository


def compiled_sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "arguments"),
    [
        ("sum_allocated_for_receipt", ("org-1", "receipt-1")),
        ("sum_allocated_for_invoice", ("org-1", "invoice-1")),
    ],
)
async def test_receipt_repository_balance_sums_exclude_reversed_allocations(method_name, arguments):
    session = SimpleNamespace(scalar=AsyncMock(return_value=Decimal("40.00")))
    repository = CustomerReceiptRepository(session)

    result = await getattr(repository, method_name)(*arguments)

    statement = session.scalar.await_args.args[0]
    sql = compiled_sql(statement)
    assert result == Decimal("40.00")
    assert "customer_receipt_allocation_reversals" in sql
    assert "NOT (EXISTS" in sql
    assert "organization_id" in sql


@pytest.mark.asyncio
async def test_customer_invoice_repository_balance_sum_excludes_reversed_allocations():
    session = SimpleNamespace(scalar=AsyncMock(return_value=Decimal("40.00")))
    repository = CustomerInvoiceRepository(session)

    result = await repository.sum_allocated_for_invoice("org-1", "invoice-1")

    sql = compiled_sql(session.scalar.await_args.args[0])
    assert result == Decimal("40.00")
    assert "customer_receipt_allocation_reversals" in sql
    assert "NOT (EXISTS" in sql
    assert "organization_id" in sql


@pytest.mark.asyncio
async def test_receipt_list_read_model_excludes_reversed_allocations():
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: []))
    )
    repository = CustomerReceiptRepository(session)

    await repository.list_with_allocated("org-1", skip=0, limit=10)

    sql = compiled_sql(session.execute.await_args.args[0])
    assert "customer_receipt_allocation_reversals" in sql
    assert "NOT (EXISTS" in sql
    assert "customer_receipts.organization_id" in sql


@pytest.mark.asyncio
async def test_invoice_list_read_model_excludes_reversed_allocations():
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: []))
    )
    repository = CustomerInvoiceRepository(session)

    await repository.list_with_allocated("org-1", skip=0, limit=10)

    sql = compiled_sql(session.execute.await_args.args[0])
    assert "customer_receipt_allocation_reversals" in sql
    assert "NOT (EXISTS" in sql
    assert "customer_invoices.organization_id" in sql
