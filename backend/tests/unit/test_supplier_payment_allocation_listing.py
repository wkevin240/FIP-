from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.services.supplier_payment_service import SupplierPaymentService


@pytest.mark.asyncio
async def test_list_allocations_returns_only_payment_allocations_in_stable_order():
    first = SimpleNamespace(id="allocation-a", payment_id="payment-1")
    second = SimpleNamespace(id="allocation-b", payment_id="payment-1")
    session = SimpleNamespace(
        scalar=AsyncMock(return_value="payment-1"),
        scalars=AsyncMock(return_value=[first, second]),
    )

    result = await SupplierPaymentService(session).list_allocations("org-1", "payment-1")

    assert result == [first, second]
    session.scalar.assert_awaited_once()
    session.scalars.assert_awaited_once()
    statement = session.scalars.await_args.args[0]
    assert len(statement._order_by_clauses) == 2


@pytest.mark.asyncio
async def test_list_allocations_returns_not_found_for_payment_outside_tenant():
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=None),
        scalars=AsyncMock(),
    )

    with pytest.raises(HTTPException) as exc:
        await SupplierPaymentService(session).list_allocations("org-1", "missing-payment")

    assert exc.value.status_code == 404
    session.scalars.assert_not_awaited()
