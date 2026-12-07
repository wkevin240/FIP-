import pytest
from pydantic import ValidationError

from app.schemas.supplier_payment_ledger_link import (
    SupplierPaymentBankReconciliationLedgerLinkCreate,
)


def test_supplier_payment_ledger_link_request_trims_identifiers():
    payload = SupplierPaymentBankReconciliationLedgerLinkCreate(
        journal_entry_id=" journal-1 ",
        idempotency_key=" link-key-1 ",
    )
    assert payload.journal_entry_id == "journal-1"
    assert payload.idempotency_key == "link-key-1"


@pytest.mark.parametrize(
    "field",
    ["journal_entry_id", "idempotency_key"],
)
def test_supplier_payment_ledger_link_request_rejects_blank_identifiers(field):
    payload = {
        "journal_entry_id": "journal-1",
        "idempotency_key": "link-key-1",
    }
    payload[field] = "   "
    with pytest.raises(ValidationError):
        SupplierPaymentBankReconciliationLedgerLinkCreate.model_validate(payload)


def test_supplier_payment_ledger_link_request_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        SupplierPaymentBankReconciliationLedgerLinkCreate.model_validate(
            {
                "journal_entry_id": "journal-1",
                "idempotency_key": "link-key-1",
                "post_journal": True,
            }
        )
