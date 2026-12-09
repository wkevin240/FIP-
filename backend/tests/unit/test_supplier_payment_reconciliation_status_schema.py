from datetime import date, datetime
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


def _persisted_reconciliation_payload(status, journal_entry_status):
    payload = _unmatched_status_payload()
    payload.update(
        status=status,
        bank_transaction={
            "id": "bank-1",
            "treasury_bank_account_id": "account-1",
            "transaction_date": date(2026, 11, 20),
            "amount": Decimal("-100.00"),
            "currency_code": "XAF",
            "external_id": "EXT-1",
            "reference": "PAY-1",
        },
        latest_event={
            "id": "event-1",
            "organization_id": "org-1",
            "bank_transaction_id": "bank-1",
            "supplier_payment_id": "payment-1",
            "event_sequence": 2,
            "event_type": "REVERSED" if status == "REVERSED" else "CONFIRMED",
            "previous_event_id": "event-previous",
            "actor_id": "manager-1",
            "idempotency_key": "event-key",
            "occurred_at": datetime(2026, 11, 20, 12, 0),
            "reason": "Reversal",
            "matching_basis": "AMOUNT_DATE",
            "evidence": None,
        },
        latest_ledger_link={
            "id": "link-1",
            "reconciliation_event_id": "event-previous" if status == "REVERSED" else "event-1",
            "journal_entry_id": "entry-1",
            "journal_entry_status": journal_entry_status,
            "link_sequence": 1,
            "previous_link_id": None,
            "actor_id": "accountant-1",
            "linked_at": datetime(2026, 11, 20, 12, 1),
        },
    )
    return payload


def test_reversed_reconciliation_accepts_historical_link_only_to_reversed_entry():
    result = SupplierPaymentReconciliationStatusResponse.model_validate(
        _persisted_reconciliation_payload("REVERSED", "REVERSED")
    )
    assert result.latest_ledger_link.journal_entry_status == "REVERSED"


@pytest.mark.parametrize(
    ("status", "journal_entry_status"),
    [
        ("REVERSED", "POSTED"),
        ("LINKED_ENTRY_REVERSED", "POSTED"),
        ("LINKED_TO_POSTED_ENTRY", "REVERSED"),
    ],
)
def test_reconciliation_status_rejects_inconsistent_linked_entry_status(
    status, journal_entry_status
):
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(
            _persisted_reconciliation_payload(status, journal_entry_status)
        )


def test_reversed_reconciliation_can_be_reported_without_a_historical_link():
    payload = _persisted_reconciliation_payload("REVERSED", "REVERSED")
    payload["latest_ledger_link"] = None
    result = SupplierPaymentReconciliationStatusResponse.model_validate(payload)
    assert result.status == "REVERSED"
    assert result.latest_ledger_link is None


@pytest.mark.parametrize(
    ("status", "event_type"),
    [
        ("PROPOSAL_PENDING", "CONFIRMED"),
        ("REJECTED", "PROPOSED"),
        ("CONFIRMED_NOT_LINKED", "REVERSED"),
        ("REVERSED", "CONFIRMED"),
    ],
)
def test_reconciliation_status_must_match_latest_event_type(status, event_type):
    payload = _persisted_reconciliation_payload(status, "REVERSED")
    payload["latest_event"]["event_type"] = event_type
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize(
    ("status", "link_event_id"),
    [
        ("LINKED_TO_POSTED_ENTRY", "different-event"),
        ("LINKED_ENTRY_REVERSED", "different-event"),
        ("REVERSED", "different-confirmation"),
    ],
)
def test_ledger_link_must_reference_the_confirmation_event(status, link_event_id):
    payload = _persisted_reconciliation_payload(
        status,
        "REVERSED" if status != "LINKED_TO_POSTED_ENTRY" else "POSTED",
    )
    payload["latest_ledger_link"]["reconciliation_event_id"] = link_event_id
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("organization_id", "other-org"),
        ("supplier_payment_id", "other-payment"),
        ("bank_transaction_id", "other-bank-transaction"),
    ],
)
def test_reconciliation_event_must_belong_to_the_returned_payment_and_bank_transaction(
    field, value
):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["latest_event"][field] = value
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


def test_reconciliation_event_bank_transaction_must_match_returned_transaction():
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["bank_transaction"]["id"] = "different-bank-transaction"
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize("sequence", [0, -1])
def test_reconciliation_status_rejects_non_positive_event_sequence(sequence):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["latest_event"]["event_sequence"] = sequence
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize("sequence", [0, -1])
def test_reconciliation_status_rejects_non_positive_ledger_link_sequence(sequence):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["latest_ledger_link"]["link_sequence"] = sequence
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize("sequence", [True, False])
def test_reconciliation_status_rejects_boolean_event_sequence(sequence):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["latest_event"]["event_sequence"] = sequence
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize("sequence", [True, False])
def test_reconciliation_status_rejects_boolean_ledger_link_sequence(sequence):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["latest_ledger_link"]["link_sequence"] = sequence
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize("sequence", [1.0, "1"])
def test_reconciliation_status_rejects_coerced_event_sequence(sequence):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["latest_event"]["event_sequence"] = sequence
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize("sequence", [1.0, "1"])
def test_reconciliation_status_rejects_coerced_ledger_link_sequence(sequence):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["latest_ledger_link"]["link_sequence"] = sequence
    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


def test_reconciliation_status_rejects_bank_transaction_currency_mismatch():
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["bank_transaction"]["currency_code"] = "EUR"

    with pytest.raises(ValidationError, match="currencies do not match"):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


def test_reconciliation_status_accepts_matching_bank_transaction_currency():
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    result = SupplierPaymentReconciliationStatusResponse.model_validate(payload)

    assert result.currency_code == result.bank_transaction.currency_code


def test_reconciliation_status_normalizes_currency_codes_before_comparison():
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["currency_code"] = " xaf "
    payload["bank_transaction"]["currency_code"] = "xaf"

    result = SupplierPaymentReconciliationStatusResponse.model_validate(payload)

    assert result.currency_code == "XAF"
    assert result.bank_transaction.currency_code == "XAF"


@pytest.mark.parametrize("currency_code", ["", "XA", "XAF1", "€AF", "ＡＢＣ"])
def test_reconciliation_status_rejects_malformed_payment_currency_code(currency_code):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["currency_code"] = currency_code

    with pytest.raises(ValidationError, match="three-letter ASCII code"):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize("currency_code", ["", "XA", "XAF1", "€AF", "ＡＢＣ"])
def test_reconciliation_status_rejects_malformed_bank_currency_code(currency_code):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["bank_transaction"]["currency_code"] = currency_code

    with pytest.raises(ValidationError, match="three-letter ASCII code"):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize("currency_code", [b"XAF", 123, True])
def test_reconciliation_status_rejects_non_string_payment_currency_code(currency_code):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["currency_code"] = currency_code

    with pytest.raises(ValidationError, match="Currency code must be a string"):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)


@pytest.mark.parametrize("currency_code", [b"XAF", 123, True])
def test_reconciliation_status_rejects_non_string_bank_currency_code(currency_code):
    payload = _persisted_reconciliation_payload("LINKED_TO_POSTED_ENTRY", "POSTED")
    payload["bank_transaction"]["currency_code"] = currency_code

    with pytest.raises(ValidationError, match="Currency code must be a string"):
        SupplierPaymentReconciliationStatusResponse.model_validate(payload)
