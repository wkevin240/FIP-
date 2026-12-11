import base64
import json
from datetime import date

import pytest
from fastapi import HTTPException

from app.services.supplier_payment_service import SupplierPaymentService


FILTERS = {
    "supplier_id": None,
    "status": None,
    "payment_method": None,
    "start_date": None,
    "end_date": None,
}


def signed_cursor(raw: bytes) -> str:
    payload = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    signature = base64.urlsafe_b64encode(
        SupplierPaymentService._worklist_cursor_signature(raw)
    ).decode("ascii").rstrip("=")
    return f"{payload}.{signature}"


def test_worklist_cursor_round_trips_canonical_payload():
    cursor = SupplierPaymentService._encode_worklist_cursor(
        "org-1", FILTERS, date(2026, 12, 11), "payment-1"
    )

    assert SupplierPaymentService._decode_worklist_cursor(
        cursor, "org-1", FILTERS
    ) == (date(2026, 12, 11), "payment-1")


def test_worklist_cursor_binds_all_active_filters():
    filters = {
        "supplier_id": "supplier-1",
        "status": "PARTIALLY_ALLOCATED",
        "payment_method": "BANK_TRANSFER",
        "start_date": "2026-12-01",
        "end_date": "2026-12-31",
    }
    cursor = SupplierPaymentService._encode_worklist_cursor(
        "org-1", filters, date(2026, 12, 11), "payment-1"
    )

    assert SupplierPaymentService._decode_worklist_cursor(
        cursor, "org-1", filters
    ) == (date(2026, 12, 11), "payment-1")


@pytest.mark.parametrize(
    ("filter_name", "changed_value"),
    [
        ("supplier_id", "supplier-2"),
        ("status", "FULLY_ALLOCATED"),
        ("payment_method", "CASH"),
        ("start_date", "2026-12-02"),
        ("end_date", "2026-12-30"),
    ],
)
def test_worklist_cursor_rejects_reuse_with_changed_filter(filter_name, changed_value):
    filters = {
        "supplier_id": "supplier-1",
        "status": "PARTIALLY_ALLOCATED",
        "payment_method": "BANK_TRANSFER",
        "start_date": "2026-12-01",
        "end_date": "2026-12-31",
    }
    cursor = SupplierPaymentService._encode_worklist_cursor(
        "org-1", filters, date(2026, 12, 11), "payment-1"
    )
    changed_filters = {**filters, filter_name: changed_value}

    with pytest.raises(HTTPException) as exc:
        SupplierPaymentService._decode_worklist_cursor(
            cursor, "org-1", changed_filters
        )

    assert exc.value.status_code == 422


@pytest.mark.parametrize(
    "payload",
    [
        '{"version":true,"organization_id":"org-1","filters":{},"payment_date":"2026-12-11","payment_id":"payment-1"}',
        '{"version":2,"version":2,"organization_id":"org-1","filters":{},"payment_date":"2026-12-11","payment_id":"payment-1"}',
        '{"version":2,"organization_id":"org-1","filters":{},"payment_date":"2026-12-11","payment_id":"payment-1","extra":1}',
    ],
)
def test_worklist_cursor_rejects_noncanonical_signed_json(payload):
    cursor = signed_cursor(payload.encode("utf-8"))

    with pytest.raises(HTTPException) as exc:
        SupplierPaymentService._decode_worklist_cursor(cursor, "org-1", {})

    assert exc.value.status_code == 422


def test_worklist_cursor_rejects_cross_organization_reuse():
    cursor = SupplierPaymentService._encode_worklist_cursor(
        "org-1", FILTERS, date(2026, 12, 11), "payment-1"
    )

    with pytest.raises(HTTPException) as exc:
        SupplierPaymentService._decode_worklist_cursor(cursor, "org-2", FILTERS)

    assert exc.value.status_code == 422


def test_worklist_cursor_rejects_noncanonical_date():
    payload = json.dumps(
        {
            "version": 2,
            "organization_id": "org-1",
            "filters": FILTERS,
            "payment_date": "2026-12-11",
            "payment_id": "payment-1",
        },
        separators=(",", ":"),
    ).replace('"2026-12-11"', '"2026-12-11T00:00:00"')
    cursor = signed_cursor(payload.encode("utf-8"))

    with pytest.raises(HTTPException) as exc:
        SupplierPaymentService._decode_worklist_cursor(cursor, "org-1", FILTERS)

    assert exc.value.status_code == 422


@pytest.mark.parametrize("cursor", ["", "a.b", "a.b.c", "x" * 1025])
def test_worklist_cursor_rejects_malformed_or_oversized_tokens(cursor):
    with pytest.raises(HTTPException) as exc:
        SupplierPaymentService._decode_worklist_cursor(cursor, "org-1", FILTERS)

    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [True, False, 1.0, "1", 0, 101])
async def test_worklist_rejects_non_integer_or_out_of_range_limit_before_database_access(limit):
    service = object.__new__(SupplierPaymentService)

    with pytest.raises(HTTPException) as exc:
        await service.list_payments("org-1", limit=limit)

    assert exc.value.status_code == 422
    assert exc.value.detail == "limit must be an integer between 1 and 100"
