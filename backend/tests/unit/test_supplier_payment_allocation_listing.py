from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.services.supplier_payment_service import SupplierPaymentService


def allocation(allocation_id="allocation-a", created_at=None):
    return SimpleNamespace(
        id=allocation_id, organization_id="org-1", payment_id="payment-1",
        invoice_id="invoice-a", supplier_id="supplier-1", amount=Decimal("25.00"),
        idempotency_key="key-a", created_by="actor-a", created_at=created_at or datetime(2026, 12, 1, tzinfo=timezone.utc),
    )


def row(item):
    return (item, "INV-001", date(2026, 11, 1), date(2026, 12, 1), "XAF", "APPROVED")


@pytest.mark.asyncio
async def test_list_allocations_returns_page_and_signed_next_cursor():
    first = allocation()
    second = allocation("allocation-b", datetime(2026, 12, 2, tzinfo=timezone.utc))
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [row(first), row(second)])),
        scalar=AsyncMock(),
    )

    result = await SupplierPaymentService(session).list_allocations("org-1", "payment-1", limit=1)

    assert [item["id"] for item in result["items"]] == ["allocation-a"]
    assert result["next_cursor"]
    statement = session.execute.await_args.args[0]
    assert statement._limit_clause.value == 2
    assert len(statement._order_by_clauses) == 2
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "supplier_payments.organization_id = supplier_payment_allocations.organization_id" in sql
    assert "supplier_invoices.organization_id = supplier_payment_allocations.organization_id" in sql


@pytest.mark.asyncio
async def test_allocation_cursor_advances_by_created_at_and_id():
    cursor = SupplierPaymentService._encode_allocation_cursor(
        "org-1", "payment-1", datetime(2026, 12, 1, tzinfo=timezone.utc), "allocation-a"
    )
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
        scalar=AsyncMock(return_value="payment-1"),
    )

    result = await SupplierPaymentService(session).list_allocations(
        "org-1", "payment-1", limit=20, cursor=cursor
    )

    assert result == {"items": [], "next_cursor": None}
    statement = session.execute.await_args.args[0]
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "supplier_payment_allocations.created_at >" in sql
    assert "supplier_payment_allocations.id >" in sql


@pytest.mark.asyncio
async def test_allocation_cursor_cannot_be_reused_for_another_payment():
    cursor = SupplierPaymentService._encode_allocation_cursor(
        "org-1", "payment-1", datetime(2026, 12, 1, tzinfo=timezone.utc), "allocation-a"
    )
    session = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock())

    with pytest.raises(HTTPException) as exc:
        await SupplierPaymentService(session).list_allocations(
            "org-1", "payment-other", cursor=cursor
        )

    assert exc.value.status_code == 422
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_allocations_returns_empty_page_for_existing_payment():
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [])),
        scalar=AsyncMock(return_value="payment-1"),
    )

    assert await SupplierPaymentService(session).list_allocations("org-1", "payment-1") == {
        "items": [], "next_cursor": None
    }


@pytest.mark.parametrize("limit", [0, 501, True, 1.5])
@pytest.mark.asyncio
async def test_list_allocations_rejects_invalid_limit_before_query(limit):
    session = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock())

    with pytest.raises(HTTPException) as exc:
        await SupplierPaymentService(session).list_allocations("org-1", "payment-1", limit=limit)

    assert exc.value.status_code == 422
    session.execute.assert_not_awaited()
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_allocations_rejects_allocation_with_unavailable_invoice():
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [
            (allocation(), None, None, None, None, None),
        ])),
        scalar=AsyncMock(),
    )

    with pytest.raises(HTTPException) as exc:
        await SupplierPaymentService(session).list_allocations("org-1", "payment-1")

    assert exc.value.status_code == 409
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_allocations_rejects_empty_cursor_before_query():
    session = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock())

    with pytest.raises(HTTPException) as exc:
        await SupplierPaymentService(session).list_allocations(
            "org-1", "payment-1", cursor=""
        )

    assert exc.value.status_code == 422
    session.execute.assert_not_awaited()
    session.scalar.assert_not_awaited()


@pytest.mark.parametrize(
    "raw_payload",
    [
        b'{"v":true,"organization_id":"org-1","payment_id":"payment-1","created_at":"2026-12-01T00:00:00+00:00","allocation_id":"allocation-a"}',
        b'{"v":1,"organization_id":"org-1","payment_id":"payment-1","created_at":"2026-12-01T00:00:00+00:00","allocation_id":"allocation-a","extra":"ignored"}',
        b'{"v":1,"v":1,"organization_id":"org-1","payment_id":"payment-1","created_at":"2026-12-01T00:00:00+00:00","allocation_id":"allocation-a"}',
    ],
)
def test_allocation_cursor_rejects_noncanonical_signed_payloads(raw_payload):
    import base64

    signature = SupplierPaymentService._allocation_cursor_signature(raw_payload)
    encoded = base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")
    signed = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")

    with pytest.raises(HTTPException) as exc:
        SupplierPaymentService._decode_allocation_cursor(
            f"{encoded}.{signed}", "org-1", "payment-1"
        )

    assert exc.value.status_code == 422

@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-12-01T00:00:00Z",
        "2026-12-01T00:00:00+0000",
        "2026-12-01T00:00:00.000000+00:00",
    ],
)
def test_allocation_cursor_rejects_noncanonical_timestamp(timestamp):
    import base64
    import json

    raw = json.dumps(
        {
            "v": 1,
            "organization_id": "org-1",
            "payment_id": "payment-1",
            "created_at": timestamp,
            "allocation_id": "allocation-a",
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    signature = base64.urlsafe_b64encode(
        SupplierPaymentService._allocation_cursor_signature(raw)
    ).decode("ascii").rstrip("=")

    with pytest.raises(HTTPException) as exc:
        SupplierPaymentService._decode_allocation_cursor(
            f"{encoded}.{signature}", "org-1", "payment-1"
        )

    assert exc.value.status_code == 422


def test_allocation_cursor_rejects_noncanonical_base64url_signature():
    import string

    cursor = SupplierPaymentService._encode_allocation_cursor(
        "org-1", "payment-1", datetime(2026, 12, 1, tzinfo=timezone.utc), "allocation-a"
    )
    encoded, signed = cursor.split(".")
    alphabet = string.ascii_uppercase + string.ascii_lowercase + string.digits + "-_"
    last_value = alphabet.index(signed[-1])
    assert last_value % 4 == 0  # SHA-256's 32-byte encoding has two unused pad bits.
    alternate = signed[:-1] + alphabet[last_value + 1]

    with pytest.raises(HTTPException) as exc:
        SupplierPaymentService._decode_allocation_cursor(
            f"{encoded}.{alternate}", "org-1", "payment-1"
        )

    assert exc.value.status_code == 422


def test_allocation_cursor_supports_maximum_identifier_lengths():
    organization_id = "o" * 128
    payment_id = "p" * 128
    allocation_id = "a" * 128
    created_at = datetime(2026, 12, 1, tzinfo=timezone.utc)

    cursor = SupplierPaymentService._encode_allocation_cursor(
        organization_id, payment_id, created_at, allocation_id
    )

    # The API accepts bounded opaque cursors up to 1024 characters. Valid
    # identifiers at their documented 128-character limits can exceed 512.
    assert len(cursor) <= 1024
    assert SupplierPaymentService._decode_allocation_cursor(
        cursor, organization_id, payment_id
    ) == (created_at, allocation_id)
