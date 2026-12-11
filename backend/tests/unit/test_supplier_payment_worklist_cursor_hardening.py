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
