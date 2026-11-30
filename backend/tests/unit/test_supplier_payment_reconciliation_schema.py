from datetime import date
from decimal import Decimal

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.models.supplier_payment import SupplierPaymentMethod
from app.schemas.supplier_payment import (
    SupplierPaymentBankMatchCandidate,
    SupplierPaymentReconciliationResponse,
)


def _candidate(**overrides):
    payload = {
        "treasury_bank_account_id": "bank-account-1",
        "bank_name": "Bank",
        "account_name": "Operating account",
        "bank_account_active": True,
        "bank_transaction_id": "bank-transaction-1",
        "source_import_id": "import-1",
        "source_format_version": "CSV_V1",
        "source_content_hash": "a" * 64,
        "source_available": True,
        "source_line_number": 2,
        "source_row_hash": "b" * 64,
        "source_line_status": "IMPORTED",
        "source_line_available": True,
        "transaction_date": date(2026, 11, 20),
        "bank_amount": Decimal("-125.50"),
        "payment_amount": Decimal("125.50"),
        "amount_difference": Decimal("0.00"),
        "date_difference_days": 0,
        "currency_code": "XAF",
        "external_id": "EXT-1",
        "reference": "PAY-1",
        "reference_match": True,
        "amount_match": True,
        "date_match": True,
        "currency_match": True,
        "match_basis": "REFERENCE_AMOUNT_DATE",
        "blockers": [],
    }
    payload.update(overrides)
    return SupplierPaymentBankMatchCandidate.model_validate(payload)


def test_supplier_payment_bank_preview_contract_preserves_signed_bank_outflow():
    candidate = _candidate()
    assert candidate.bank_amount == Decimal("-125.50")
    assert candidate.payment_amount == Decimal("125.50")
    assert candidate.match_basis == "REFERENCE_AMOUNT_DATE"


def test_supplier_payment_bank_preview_rejects_credit_as_supplier_payment_candidate():
    with pytest.raises(ValidationError):
        _candidate(bank_amount=Decimal("125.50"))


def test_supplier_payment_reconciliation_response_cannot_claim_automatic_match():
    response = SupplierPaymentReconciliationResponse(
        payment_id="payment-1",
        organization_id="organization-1",
        payment_reference="PAY-1",
        payment_date=date(2026, 11, 20),
        currency_code="XAF",
        payment_amount=Decimal("125.50"),
        payment_method=SupplierPaymentMethod.BANK_TRANSFER,
        payment_reversed=False,
        reversal_id=None,
        status="CANDIDATE_FOUND",
        candidate_count=1,
        candidates_truncated=False,
        candidates=[_candidate()],
        blockers=[],
    )
    assert response.automatic_match_created is False
    assert response.requires_human_confirmation is True

    with pytest.raises(ValidationError):
        SupplierPaymentReconciliationResponse.model_validate(
            {
                **response.model_dump(),
                "automatic_match_created": True,
            }
        )



def test_supplier_payment_bank_preview_exposes_source_row_provenance():
    candidate = _candidate()
    assert candidate.source_available is True
    assert candidate.source_line_available is True
    assert candidate.source_line_number == 2
    assert candidate.source_line_status == "IMPORTED"
    assert candidate.source_row_hash == "b" * 64


def test_supplier_payment_bank_preview_rejects_invalid_source_row_hash():
    with pytest.raises(ValidationError):
        _candidate(source_row_hash="not-a-sha256")


def test_supplier_payment_bank_preview_can_report_missing_source_line_without_fabricating_provenance():
    candidate = _candidate(
        source_line_number=None,
        source_row_hash=None,
        source_line_status=None,
        source_line_available=False,
        blockers=["ORIGINAL_BANK_STATEMENT_LINE_UNAVAILABLE"],
    )
    assert candidate.source_line_available is False
    assert candidate.source_line_number is None
    assert candidate.source_row_hash is None
    assert candidate.source_line_status is None



def test_supplier_payment_bank_preview_exposes_active_reconciliation_state():
    candidate = _candidate(
        reconciliation_event_id="reconciliation-event-1",
        reconciliation_status="PROPOSAL_PENDING",
        blockers=["BANK_MOVEMENT_ALREADY_RECONCILED"],
    )
    assert candidate.reconciliation_event_id == "reconciliation-event-1"
    assert candidate.reconciliation_status == "PROPOSAL_PENDING"
    assert "BANK_MOVEMENT_ALREADY_RECONCILED" in candidate.blockers


def test_supplier_payment_reconciliation_proposal_request_normalizes_identifiers():
    from app.schemas.supplier_payment import SupplierPaymentBankReconciliationProposalCreate

    payload = SupplierPaymentBankReconciliationProposalCreate(
        bank_transaction_id=" bank-transaction-1 ",
        idempotency_key=" proposal-key-1 ",
    )
    assert payload.bank_transaction_id == "bank-transaction-1"
    assert payload.idempotency_key == "proposal-key-1"


def test_supplier_payment_reconciliation_reason_request_rejects_blank_reason():
    from pydantic import ValidationError
    from app.schemas.supplier_payment import SupplierPaymentBankReconciliationReasonCreate

    with pytest.raises(ValidationError):
        SupplierPaymentBankReconciliationReasonCreate(
            idempotency_key="decision-key",
            reason="   ",
        )



@pytest.mark.parametrize("event_type,previous_type", [("REJECTED", "PROPOSED"), ("REVERSED", "CONFIRMED")])
@pytest.mark.parametrize("reason", [None, "   "])
@pytest.mark.asyncio
async def test_supplier_payment_reconciliation_service_rejects_blank_decision_reason_before_database_access(
    event_type,
    previous_type,
    reason,
):
    from app.services.supplier_payment_reconciliation_service import (
        SupplierPaymentReconciliationService,
    )

    session = AsyncMock()
    service = SupplierPaymentReconciliationService(session)
    service._transaction_for_update = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        if event_type == "REJECTED":
            await service.reject(
                organization_id="organization-1",
                actor_id="manager-1",
                payment_id="payment-1",
                bank_transaction_id="bank-transaction-1",
                proposal_id="previous-event-1",
                idempotency_key="decision-key-1",
                reason=reason,
            )
        else:
            await service.reverse(
                organization_id="organization-1",
                actor_id="manager-1",
                payment_id="payment-1",
                bank_transaction_id="bank-transaction-1",
                confirmation_event_id="previous-event-1",
                idempotency_key="decision-key-1",
                reason=reason,
            )

    assert exc_info.value.status_code == 422
    service._transaction_for_update.assert_not_awaited()
    session.scalar.assert_not_awaited()
