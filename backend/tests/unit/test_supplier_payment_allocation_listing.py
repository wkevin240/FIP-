from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.services.supplier_payment_service import SupplierPaymentService


@pytest.mark.asyncio
async def test_list_allocations_includes_invoice_identity_and_stable_order():
    first = SimpleNamespace(
        id="allocation-a", organization_id="org-1", payment_id="payment-1",
        invoice_id="invoice-a", supplier_id="supplier-1", amount=Decimal("25.00"),
        idempotency_key="key-a", created_by="actor-a", created_at=None,
    )
    second = SimpleNamespace(
        id="allocation-b", organization_id="org-1", payment_id="payment-1",
        invoice_id="invoice-b", supplier_id="supplier-1", amount=Decimal("75.00"),
        idempotency_key="key-b", created_by="actor-a", created_at=None,
    )
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [
            (first, "INV-001", date(2026, 11, 1), date(2026, 12, 1), "XAF", "APPROVED"),
            (second, "INV-002", date(2026, 11, 2), date(2026, 12, 2), "XAF", "APPROVED"),
        ])),
        scalar=AsyncMock(),
    )

    result = await SupplierPaymentService(session).list_allocations("org-1", "payment-1")

    assert [item["invoice_number"] for item in result] == ["INV-001", "INV-002"]
    assert result[0]["invoice_status"] == "APPROVED"
    assert result[1]["currency_code"] == "XAF"
    statement = session.execute.await_args.args[0]
    assert len(statement._order_by_clauses) == 2

    # Both joins must be tenant-scoped, not merely the outer allocation filter.
    compiled_sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "supplier_payments.organization_id = supplier_payment_allocations.organization_id" in compiled_sql
    assert "supplier_invoices.organization_id = supplier_payment_allocations.organization_id" in compiled_sql


@pytest.mark.asyncio
async def test_list_allocations_returns_empty_list_for_existing_unallocated_payment():
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
        scalar=AsyncMock(return_value="payment-1"),
    )

    result = await SupplierPaymentService(session).list_allocations("org-1", "payment-1")

    assert result == []
    session.scalar.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_allocations_returns_not_found_for_payment_outside_tenant():
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
        scalar=AsyncMock(return_value=None),
    )

    with pytest.raises(HTTPException) as exc:
        await SupplierPaymentService(session).list_allocations("org-1", "missing-payment")

    assert exc.value.status_code == 404
    session.scalar.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_allocations_applies_bounded_offset_pagination():
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
        scalar=AsyncMock(return_value="payment-1"),
    )

    result = await SupplierPaymentService(session).list_allocations(
        "org-1", "payment-1", limit=25, offset=50
    )

    assert result == []
    statement = session.execute.await_args.args[0]
    assert statement._limit_clause.value == 25
    assert statement._offset_clause.value == 50


@pytest.mark.parametrize(
    ("limit", "offset"),
    [
        (501, 0),
        (0, 0),
        (True, 0),
        (1.5, 0),
        (100, False),
        (100, 2.5),
        (100, -1),
    ],
)
@pytest.mark.asyncio
async def test_list_allocations_rejects_invalid_pagination_before_query(limit, offset):
    session = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock())

    with pytest.raises(HTTPException) as exc:
        await SupplierPaymentService(session).list_allocations(
            "org-1", "payment-1", limit=limit, offset=offset
        )

    assert exc.value.status_code == 422
    session.execute.assert_not_awaited()
    session.scalar.assert_not_awaited()


def test_allocation_creation_response_preserves_orm_attribute_contract():
    from app.schemas.supplier_payment import SupplierPaymentAllocationCreatedResponse

    allocation = SimpleNamespace(
        id="allocation-1",
        organization_id="org-1",
        payment_id="payment-1",
        invoice_id="invoice-1",
        supplier_id="supplier-1",
        amount=Decimal("10.00"),
        idempotency_key="allocation-key",
        created_by="actor-1",
        created_at=None,
    )

    response = SupplierPaymentAllocationCreatedResponse.model_validate(allocation)

    assert response.id == "allocation-1"
    assert response.amount == Decimal("10.00")


@pytest.mark.asyncio
async def test_list_allocations_rejects_allocation_with_unavailable_invoice():
    allocation = SimpleNamespace(
        id="allocation-orphan", organization_id="org-1", payment_id="payment-1",
        invoice_id="invoice-hidden", supplier_id="supplier-1",
        amount=Decimal("10.00"), idempotency_key="key-orphan",
        created_by="actor-a", created_at=None,
    )
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [
            (allocation, None, None, None, None, None),
        ])),
        scalar=AsyncMock(),
    )

    with pytest.raises(HTTPException) as exc:
        await SupplierPaymentService(session).list_allocations("org-1", "payment-1")

    assert exc.value.status_code == 409
    session.scalar.assert_not_awaited()

@pytest.mark.asyncio
async def test_list_allocations_preserves_original_allocation_history_after_reversal():
    allocation = SimpleNamespace(
        id="allocation-before-reversal",
        organization_id="org-1",
        payment_id="payment-reversed",
        invoice_id="invoice-1",
        supplier_id="supplier-1",
        amount=Decimal("40.00"),
        idempotency_key="allocation-key",
        created_by="actor-1",
        created_at=None,
    )
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [
            (allocation, "INV-100", date(2026, 11, 1), date(2026, 12, 1), "XAF", "APPROVED"),
        ])),
        scalar=AsyncMock(),
    )

    result = await SupplierPaymentService(session).list_allocations(
        "org-1", "payment-reversed"
    )

    # Reversal is an append-only event: it changes the payment's active status,
    # not the historical fact that this allocation was recorded.
    assert len(result) == 1
    assert result[0]["id"] == "allocation-before-reversal"
    assert result[0]["amount"] == Decimal("40.00")
    statement = session.execute.await_args.args[0]
    compiled_sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "supplier_payment_reversals" not in compiled_sql
