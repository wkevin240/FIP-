from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.supplier_payment_reconciliation_status import (
    SupplierPaymentReconciliationStatusResponse,
)


def _unmatched_status_payload():
    return {
        "organization_id": "org-1",
        "supplier_payment_id": "payment-1",
        "supplier_id": "supplier-1",
        "supplier_code_snapshot": "SUP-1",
        "supplier_name_snapshot": "Supplier One",
        "payment_reference": "PAY-1",
        "payment_date": date(2026, 11, 20),
        "amount": Decimal("100.00"),
        "currency_code": "XAF",
        "payment_method": "BANK_TRANSFER",
        "payment_reversed": False,
        "status": "UNMATCHED",
        "bank_transaction": None,
        "latest_event": None,
        "latest_ledger_link": None,
    }


def test_supplier_payment_reconciliation_status_accepts_unmatched_snapshot():
    result = SupplierPaymentReconciliationStatusResponse.model_validate(
        _unmatched_status_payload()
    )
    assert result.status == "UNMATCHED"
    assert result.latest_event is None
    assert result.latest_ledger_link is None
    assert result.payment_reversed is False


def test_supplier_payment_reconciliation_status_rejects_unknown_state():
    payload = _unmatched_status_payload()
    payload["status"] = "BANK_SETTLED"
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


def test_supplier_payment_reconciliation_status_rejects_unexpected_fields():
    payload = _unmatched_status_payload()
    payload["journal_entry_created_automatically"] = True
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


def test_supplier_payment_reconciliation_status_accepts_not_applicable_state():
    payload = _unmatched_status_payload()
    payload["payment_method"] = "CASH"
    payload["status"] = "NOT_APPLICABLE"
    result = SupplierPaymentReconciliationStatusResponse.model_validate(payload)
    assert result.payment_method.value == "CASH"
    assert result.status == "NOT_APPLICABLE"


@pytest.mark.parametrize(
    ("payment_method", "status"),
    [
        ("BANK_TRANSFER", "NOT_APPLICABLE"),
        ("CASH", "UNMATCHED"),
        ("CASH", "LINKED_TO_POSTED_ENTRY"),
    ],
)
def test_supplier_payment_reconciliation_status_rejects_inconsistent_method_state(
    payment_method, status
):
    payload = _unmatched_status_payload()
    payload["payment_method"] = payment_method
    payload["status"] = status
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize(
    ("status", "bank_transaction", "latest_event", "latest_ledger_link"),
    [
        ("PROPOSAL_PENDING", None, None, None),
        ("REJECTED", None, None, None),
        ("LINKED_TO_POSTED_ENTRY", None, None, None),
        ("UNMATCHED", {"id": "bank-1"}, None, None),
    ],
)
def test_supplier_payment_reconciliation_status_requires_consistent_evidence(
    status, bank_transaction, latest_event, latest_ledger_link
):
    payload = _unmatched_status_payload()
    payload.update(
        status=status,
        bank_transaction=bank_transaction,
        latest_event=latest_event,
        latest_ledger_link=latest_ledger_link,
    )
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


def test_supplier_payment_reconciliation_status_rejects_active_cycle_after_payment_reversal():
    payload = _unmatched_status_payload()
    payload.update(
        payment_reversed=True,
        status="PROPOSAL_PENDING",
        bank_transaction={"id": "bank-1"},
    )
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)
