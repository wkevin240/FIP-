import hashlib
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.services.treasury.customer_receipt_matching_service import (
    CustomerReceiptBankMatchingService,
)


def bank_account(**overrides):
    values = {"id": "bank-account-1", "currency_code": "XAF"}
    values.update(overrides)
    return SimpleNamespace(**values)


def bank_transaction(**overrides):
    values = {
        "id": "bank-transaction-1",
        "source_import_id": "import-1",
        "transaction_date": date(2026, 11, 28),
        "amount": Decimal("100.00"),
        "external_id": "BANK-EXT-1",
        "row_hash": "b" * 64,
        "reference": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def source_import(**overrides):
    values = {
        "id": "import-1",
        "format_version": "CSV_V2",
        "content_hash": hashlib.sha256(b"source").hexdigest(),
        "source_content": b"source",
        "source_size_bytes": 6,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def source_line_record(**overrides):
    values = {
        "line_number": 2,
        "external_id": "BANK-EXT-1",
        "row_hash": "b" * 64,
        "status": "IMPORTED",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def receipt(**overrides):
    values = {
        "id": "receipt-1",
        "receipt_number": "RCPT-001",
        "customer_id": "customer-1",
        "receipt_date": date(2026, 11, 28),
        "amount": Decimal("100.00"),
        "currency_code": "XAF",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def make_service(
    *,
    account=None,
    transaction=None,
    import_record=None,
    source_line=None,
    candidates=None,
    competing_count=0,
):
    service = CustomerReceiptBankMatchingService.__new__(CustomerReceiptBankMatchingService)
    service.repository = SimpleNamespace(
        get_bank_account=AsyncMock(return_value=account or bank_account()),
        get_bank_transaction=AsyncMock(return_value=transaction or bank_transaction()),
        get_source_import=AsyncMock(return_value=import_record or source_import()),
        get_source_line=AsyncMock(
            return_value=(
                source_line
                if source_line is not None
                else source_line_record()
            )
        ),
        list_candidate_receipts=AsyncMock(return_value=candidates or []),
        count_competing_bank_transactions=AsyncMock(return_value=competing_count),
    )
    return service


@pytest.mark.asyncio
async def test_exact_amount_date_and_currency_returns_candidate_without_mutation():
    service = make_service(candidates=[receipt()])

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1")

    assert result.status == "CANDIDATE_FOUND"
    assert result.candidate_count == 1
    assert result.source_sha256_verified is True
    assert result.source_line_available is True
    assert result.source_line_number == 2
    assert result.candidates[0].match_basis == "AMOUNT_DATE"
    assert result.candidates[0].amount_difference == Decimal("0.00")
    assert result.candidates[0].date_difference_days == 0
    assert result.requires_human_confirmation is True
    assert result.automatic_match_created is False
    service.repository.list_candidate_receipts.assert_awaited_once()
    service.repository.count_competing_bank_transactions.assert_awaited_once()


@pytest.mark.asyncio
async def test_exact_receipt_reference_with_amount_and_date_conflicts_is_not_confirmed():
    service = make_service(
        transaction=bank_transaction(reference="RCPT-001"),
        candidates=[
            receipt(
                amount=Decimal("99.00"),
                receipt_date=date(2026, 11, 27),
            )
        ],
    )

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1")

    assert result.status == "REFERENCE_CONFLICT"
    assert result.candidates[0].reference_match is True
    assert result.candidates[0].amount_difference == Decimal("-1.00")
    assert result.candidates[0].date_difference_days == -1
    assert "RECEIPT_AMOUNT_DIFFERENCE" in result.blockers
    assert "RECEIPT_DATE_DIFFERENCE" in result.blockers
    assert result.automatic_match_created is False


@pytest.mark.asyncio
async def test_reference_candidate_with_currency_mismatch_is_exposed_as_conflict():
    service = make_service(
        transaction=bank_transaction(reference="RCPT-001"),
        candidates=[receipt(currency_code="USD")],
    )

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1")

    assert result.status == "REFERENCE_CONFLICT"
    assert result.candidates[0].currency_match is False
    assert "RECEIPT_CURRENCY_MISMATCH" in result.blockers


@pytest.mark.asyncio
async def test_multiple_receipts_are_ambiguous_and_never_selected():
    service = make_service(candidates=[receipt(), receipt(id="receipt-2", receipt_number="RCPT-002")])

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1")

    assert result.status == "AMBIGUOUS"
    assert result.candidate_count == 2
    assert "MULTIPLE_CUSTOMER_RECEIPT_CANDIDATES" in result.blockers
    assert result.automatic_match_created is False


@pytest.mark.asyncio
async def test_competing_bank_movements_make_single_receipt_candidate_ambiguous():
    service = make_service(candidates=[receipt()], competing_count=1)

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1")

    assert result.status == "AMBIGUOUS"
    assert result.competing_bank_transaction_count == 1
    assert "COMPETING_BANK_MOVEMENTS" in result.blockers


@pytest.mark.asyncio
async def test_outflow_is_not_matched_to_customer_receipts():
    service = make_service(transaction=bank_transaction(amount=Decimal("-5.00")))

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1")

    assert result.status == "NOT_APPLICABLE"
    assert result.blockers == ["BANK_MOVEMENT_IS_OUTFLOW"]
    service.repository.list_candidate_receipts.assert_not_awaited()
    service.repository.count_competing_bank_transactions.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_candidate_and_unavailable_source_are_explicit():
    service = make_service(
        import_record=source_import(source_content=None, source_size_bytes=None),
        candidates=[],
    )

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1")

    assert result.status == "NO_CANDIDATE"
    assert result.source_available is False
    assert "ORIGINAL_BANK_STATEMENT_SOURCE_UNAVAILABLE" in result.blockers
    assert "NO_CUSTOMER_RECEIPT_CANDIDATE" in result.blockers




@pytest.mark.asyncio
async def test_hash_mismatch_blocks_customer_receipt_candidate():
    service = make_service(
        import_record=source_import(content_hash="0" * 64),
        candidates=[receipt()],
    )

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1")

    assert result.status == "EVIDENCE_INCOMPLETE"
    assert result.source_available is True
    assert result.source_sha256_verified is False
    assert "ORIGINAL_BANK_STATEMENT_SOURCE_HASH_MISMATCH" in result.blockers


@pytest.mark.asyncio
async def test_missing_import_line_blocks_customer_receipt_candidate():
    service = make_service(candidates=[receipt()])
    service.repository.get_source_line = AsyncMock(return_value=None)

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1")

    assert result.status == "EVIDENCE_INCOMPLETE"
    assert result.source_sha256_verified is True
    assert result.source_line_available is False
    assert "ORIGINAL_BANK_STATEMENT_SOURCE_LINE_UNAVAILABLE" in result.blockers


@pytest.mark.asyncio
async def test_candidate_list_truncation_is_ambiguous():
    rows = [receipt(id=f"receipt-{index}", receipt_number=f"RCPT-{index}") for index in range(3)]
    service = make_service(candidates=rows)

    result = await service.preview("org-1", "bank-account-1", "bank-transaction-1", limit=2)

    assert result.status == "AMBIGUOUS"
    assert result.candidate_count == 2
    assert result.candidates_truncated is True
    assert "CUSTOMER_RECEIPT_CANDIDATES_TRUNCATED" in result.blockers


@pytest.mark.asyncio
async def test_bank_account_and_transaction_lookups_are_tenant_scoped():
    service = make_service(account=None)
    service.repository.get_bank_account = AsyncMock(return_value=None)

    with pytest.raises(HTTPException) as error:
        await service.preview("other-org", "bank-account-1", "bank-transaction-1")

    assert error.value.status_code == 404
    service.repository.get_bank_transaction.assert_not_awaited()
