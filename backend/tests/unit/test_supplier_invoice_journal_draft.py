from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.supplier_invoices import router
from app.core.enums.accounting import FiscalPeriodStatus
from app.core.enums.users import MembershipRole
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.supplier_invoice import SupplierInvoiceStatus
from app.schemas.supplier_invoice_journal_draft import (
    SupplierInvoiceJournalDraftCreate,
    SupplierInvoiceJournalDraftVoidDecision,
    SupplierInvoiceJournalDraftVoidRequest,
)
from app.services.permission_service import PermissionService
from app.services.supplier_invoice_journal_draft_service import SupplierInvoiceJournalDraftService


class FakeScalars:
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        return iter(self.rows)


class FakeSession:
    def __init__(self, scalar_values=(), scalar_rows=()):
        self.scalar = AsyncMock(side_effect=list(scalar_values))
        self.scalars = AsyncMock(return_value=FakeScalars(scalar_rows))
        self.added = []
        self.add = Mock(side_effect=self.added.append)
        self.flush = AsyncMock()
        self.commit = AsyncMock()
        self.rollback = AsyncMock()


def _invoice():
    return SimpleNamespace(
        id="invoice-1",
        organization_id="org-1",
        invoice_number="INV-2026-001",
        description="Office equipment",
        status=SupplierInvoiceStatus.APPROVED,
        created_by="invoice-creator",
        approved_by="invoice-approver",
        currency_code="XAF",
        subtotal=Decimal("100.00"),
        tax_amount=Decimal("18.00"),
        total_amount=Decimal("118.00"),
    )


def _coding():
    return SimpleNamespace(
        id="coding-1",
        invoice_id="invoice-1",
        status="APPROVED",
        created_by="coding-creator",
        decided_by="coding-reviewer",
        currency_code_snapshot="XAF",
        subtotal_snapshot=Decimal("100.00"),
        tax_amount_snapshot=Decimal("18.00"),
        total_amount_snapshot=Decimal("118.00"),
        payable_account_id="payable-1",
        tax_component_account_id="tax-1",
        lines=[
            SimpleNamespace(
                line_number=1,
                account_id="expense-1",
                amount=Decimal("100.00"),
                description="Manual subtotal allocation",
            )
        ],
    )


def _request():
    return SupplierInvoiceJournalDraftCreate(
        coding_id="coding-1",
        fiscal_period_id="period-1",
        entry_date=date(2026, 11, 15),
    )


def _accounts():
    return [
        SimpleNamespace(id="expense-1", is_active=True),
        SimpleNamespace(id="payable-1", is_active=True),
        SimpleNamespace(id="tax-1", is_active=True),
    ]


def test_journal_draft_request_normalizes_identifiers() -> None:
    request = SupplierInvoiceJournalDraftCreate(
        coding_id=" coding-1 ",
        fiscal_period_id=" period-1 ",
        entry_date="2026-11-15",
    )
    assert request.coding_id == "coding-1"
    assert request.fiscal_period_id == "period-1"


@pytest.mark.parametrize("field", ["coding_id", "fiscal_period_id"])
def test_journal_draft_request_rejects_blank_identifiers(field: str) -> None:
    values = {
        "coding_id": "coding-1",
        "fiscal_period_id": "period-1",
        "entry_date": date(2026, 11, 15),
    }
    values[field] = "   "
    with pytest.raises(ValidationError):
        SupplierInvoiceJournalDraftCreate(**values)


def test_accountant_can_create_journal_drafts_but_manager_and_auditor_cannot() -> None:
    assert PermissionService.role_allows(MembershipRole.ACCOUNTANT.value, "journal_entry:create")
    assert not PermissionService.role_allows(MembershipRole.MANAGER.value, "journal_entry:create")
    assert not PermissionService.role_allows(MembershipRole.AUDITOR.value, "journal_entry:create")
    assert PermissionService.role_allows(MembershipRole.MANAGER.value, "journal_entry:read")


def test_supplier_invoice_journal_draft_routes_are_registered() -> None:
    routes = {
        (route.path, method)
        for route in router.routes
        for method in getattr(route, "methods", set())
    }
    assert ("/{invoice_id}/accounting-journal-draft", "POST") in routes
    assert ("/{invoice_id}/accounting-journal-draft", "GET") in routes


@pytest.mark.asyncio
async def test_create_journal_draft_uses_approved_manual_coding_and_stays_draft() -> None:
    invoice = _invoice()
    coding = _coding()
    organization = SimpleNamespace(functional_currency_code="XAF")
    period = SimpleNamespace(
        status=FiscalPeriodStatus.OPEN,
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 30),
    )
    session = FakeSession(
        scalar_values=[None, invoice, None, coding, organization, period, None, None],
        scalar_rows=_accounts(),
    )
    service = SupplierInvoiceJournalDraftService(session)
    service.audit_repository.append = AsyncMock()

    draft = await service.create_draft(
        "org-1",
        "journal-creator",
        "invoice-1",
        "request-1",
        _request(),
    )

    assert draft.invoice_id == "invoice-1"
    assert draft.coding_id == "coding-1"
    assert draft.journal_entry.status == JournalEntryStatus.DRAFT
    assert draft.journal_entry.created_by == "journal-creator"
    assert draft.journal_entry.reference == "INV-2026-001"
    assert len(draft.journal_entry.lines) == 3
    assert [
        (line.account_id, line.debit, line.credit)
        for line in draft.journal_entry.lines
    ] == [
        ("expense-1", Decimal("100.00"), Decimal("0.00")),
        ("tax-1", Decimal("18.00"), Decimal("0.00")),
        ("payable-1", Decimal("0.00"), Decimal("118.00")),
    ]
    assert any(isinstance(item, JournalEntry) for item in session.added)
    assert any(item is draft for item in session.added)
    session.commit.assert_awaited_once()
    assert service.audit_repository.append.await_count == 2
    assert service.audit_repository.append.await_args_list[0].args[0].action == "JOURNAL_ENTRY_CREATED"
    assert service.audit_repository.append.await_args_list[1].args[0].action == (
        "SUPPLIER_INVOICE_JOURNAL_DRAFT_CREATED"
    )


@pytest.mark.asyncio
async def test_journal_draft_requires_approved_coding() -> None:
    invoice = _invoice()
    coding = _coding()
    coding.status = "DRAFT"
    session = FakeSession(scalar_values=[None, invoice, None, coding])
    service = SupplierInvoiceJournalDraftService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.create_draft(
            "org-1",
            "journal-creator",
            "invoice-1",
            "request-1",
            _request(),
        )

    assert exc_info.value.status_code == 409
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_journal_draft_creator_must_be_separate_from_invoice_and_coding_actors() -> None:
    session = FakeSession(scalar_values=[None, _invoice(), None, _coding()])
    service = SupplierInvoiceJournalDraftService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.create_draft(
            "org-1",
            "coding-reviewer",
            "invoice-1",
            "request-1",
            _request(),
        )

    assert exc_info.value.status_code == 403
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_idempotent_journal_draft_retry_returns_existing_record() -> None:
    request = _request()
    request_hash = SupplierInvoiceJournalDraftService._request_hash("invoice-1", request)
    existing = SimpleNamespace(
        invoice_id="invoice-1",
        request_hash=request_hash,
        journal_entry=SimpleNamespace(status=JournalEntryStatus.DRAFT),
    )
    session = FakeSession(scalar_values=[existing])
    service = SupplierInvoiceJournalDraftService(session)

    result = await service.create_draft(
        "org-1",
        "journal-creator",
        "invoice-1",
        "request-1",
        request,
    )

    assert result is existing
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_idempotency_is_rechecked_after_waiting_for_invoice_lock() -> None:
    request = _request()
    request_hash = SupplierInvoiceJournalDraftService._request_hash("invoice-1", request)
    existing = SimpleNamespace(
        invoice_id="invoice-1",
        request_hash=request_hash,
        journal_entry=SimpleNamespace(status=JournalEntryStatus.DRAFT),
    )
    session = FakeSession(scalar_values=[None, _invoice(), existing])
    service = SupplierInvoiceJournalDraftService(session)

    result = await service.create_draft(
        "org-1",
        "journal-creator",
        "invoice-1",
        "request-1",
        request,
    )

    assert result is existing
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_journal_draft_rejects_payable_account_reused_as_a_debit_allocation() -> None:
    invoice = _invoice()
    coding = _coding()
    coding.lines[0].account_id = coding.payable_account_id
    period = SimpleNamespace(
        status=FiscalPeriodStatus.OPEN,
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 30),
    )
    session = FakeSession(
        scalar_values=[None, invoice, None, coding, SimpleNamespace(functional_currency_code="XAF"), period],
    )
    service = SupplierInvoiceJournalDraftService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.create_draft(
            "org-1",
            "journal-creator",
            "invoice-1",
            "request-1",
            _request(),
        )

    assert exc_info.value.status_code == 409
    session.commit.assert_not_awaited()


def test_journal_draft_void_routes_are_registered() -> None:
    routes = {
        (route.path, method)
        for route in router.routes
        for method in getattr(route, "methods", set())
    }
    assert (
        "/{invoice_id}/accounting-journal-draft/{draft_id}/void-request",
        "POST",
    ) in routes
    assert (
        "/{invoice_id}/accounting-journal-draft/{draft_id}/void-decision",
        "POST",
    ) in routes
    assert (
        "/{invoice_id}/accounting-journal-draft/{draft_id}/void-lifecycle",
        "GET",
    ) in routes


def test_journal_draft_void_permissions_preserve_maker_checker_roles() -> None:
    assert PermissionService.role_allows(
        MembershipRole.ACCOUNTANT.value,
        "supplier_invoice:request_journal_draft_void",
    )
    assert not PermissionService.role_allows(
        MembershipRole.ACCOUNTANT.value,
        "supplier_invoice:decide_journal_draft_void",
    )
    assert PermissionService.role_allows(
        MembershipRole.MANAGER.value,
        "supplier_invoice:decide_journal_draft_void",
    )
    assert not PermissionService.role_allows(
        MembershipRole.MANAGER.value,
        "supplier_invoice:request_journal_draft_void",
    )


@pytest.mark.parametrize("schema", [SupplierInvoiceJournalDraftVoidRequest, SupplierInvoiceJournalDraftVoidDecision])
@pytest.mark.parametrize("reason", ["", "   "])
def test_journal_draft_void_contract_rejects_blank_reasons(schema, reason: str) -> None:
    payload = {"reason": reason}
    if schema is SupplierInvoiceJournalDraftVoidDecision:
        payload["approve"] = False
    with pytest.raises(ValidationError):
        schema(**payload)


def test_journal_draft_void_contract_normalizes_reason() -> None:
    assert SupplierInvoiceJournalDraftVoidRequest(reason="  Correct the period  ").reason == "Correct the period"
    decision = SupplierInvoiceJournalDraftVoidDecision(
        approve=True,
        reason="  Approved after review  ",
    )
    assert decision.reason == "Approved after review"


@pytest.mark.asyncio
async def test_request_void_appends_reasoned_event_and_audit() -> None:
    draft_ref = SimpleNamespace(journal_entry_id="journal-1")
    journal = SimpleNamespace(status=JournalEntryStatus.DRAFT, id="journal-1")
    invoice = SimpleNamespace(id="invoice-1")
    draft = SimpleNamespace(id="draft-1", created_by="draft-creator")
    session = FakeSession(
        scalar_values=[draft_ref, journal, invoice, draft],
        scalar_rows=[],
    )
    service = SupplierInvoiceJournalDraftService(session)
    service.audit_repository.append = AsyncMock()

    event = await service.request_void(
        "org-1",
        "requester",
        "invoice-1",
        "draft-1",
        "  Correct the accounting date  ",
    )

    assert event.event_type == "VOID_REQUESTED"
    assert event.sequence_number == 1
    assert event.reason == "Correct the accounting date"
    assert event.actor_id == "requester"
    session.flush.assert_awaited_once()
    session.commit.assert_awaited_once()
    assert service.audit_repository.append.await_args.args[0].action == (
        "SUPPLIER_INVOICE_JOURNAL_DRAFT_VOID_REQUESTED"
    )


@pytest.mark.asyncio
async def test_decide_void_appends_approval_as_a_distinct_actor() -> None:
    draft_ref = SimpleNamespace(journal_entry_id="journal-1")
    journal = SimpleNamespace(status=JournalEntryStatus.DRAFT, id="journal-1")
    invoice = SimpleNamespace(id="invoice-1")
    draft = SimpleNamespace(id="draft-1", created_by="draft-creator")
    request_event = SimpleNamespace(
        sequence_number=1,
        request_id="request-1",
        event_type="VOID_REQUESTED",
        actor_id="requester",
    )
    session = FakeSession(
        scalar_values=[draft_ref, journal, invoice, draft],
        scalar_rows=[request_event],
    )
    service = SupplierInvoiceJournalDraftService(session)
    service.audit_repository.append = AsyncMock()

    event = await service.decide_void(
        "org-1",
        "manager",
        "invoice-1",
        "draft-1",
        True,
        "  Approved after independent review  ",
    )

    assert event.event_type == "VOID_APPROVED"
    assert event.sequence_number == 2
    assert event.request_id == "request-1"
    assert event.reason == "Approved after independent review"
    assert event.actor_id == "manager"
    session.flush.assert_awaited_once()
    session.commit.assert_awaited_once()
    assert service.audit_repository.append.await_args.args[0].action == (
        "SUPPLIER_INVOICE_JOURNAL_DRAFT_VOID_APPROVED"
    )


@pytest.mark.asyncio
async def test_draft_creator_cannot_request_or_decide_own_void() -> None:
    draft_ref = SimpleNamespace(journal_entry_id="journal-1")
    journal = SimpleNamespace(status=JournalEntryStatus.DRAFT, id="journal-1")
    invoice = SimpleNamespace(id="invoice-1")
    draft = SimpleNamespace(id="draft-1", created_by="draft-creator")

    request_session = FakeSession(
        scalar_values=[draft_ref, journal, invoice, draft],
        scalar_rows=[],
    )
    request_service = SupplierInvoiceJournalDraftService(request_session)
    with pytest.raises(HTTPException) as request_error:
        await request_service.request_void(
            "org-1", "draft-creator", "invoice-1", "draft-1", "Correction required"
        )
    assert request_error.value.status_code == 403
    request_session.commit.assert_not_awaited()

    request_event = SimpleNamespace(
        sequence_number=1,
        request_id="request-1",
        event_type="VOID_REQUESTED",
        actor_id="requester",
    )
    decision_session = FakeSession(
        scalar_values=[draft_ref, journal, invoice, draft],
        scalar_rows=[request_event],
    )
    decision_service = SupplierInvoiceJournalDraftService(decision_session)
    with pytest.raises(HTTPException) as decision_error:
        await decision_service.decide_void(
            "org-1", "draft-creator", "invoice-1", "draft-1", True, "Cannot self-approve"
        )
    assert decision_error.value.status_code == 403
    decision_session.commit.assert_not_awaited()
