from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.models.customer_invoice import CustomerInvoiceStatus
from app.schemas.invoicing.customer_invoice import (
    CustomerInvoiceAccountingEntryCreate,
    CustomerInvoiceCreate,
    CustomerInvoiceUpdate,
)
from app.services.invoicing.customer_invoice_service import CustomerInvoiceService


def invoice_entity(**overrides):
    values = {
        "id": "invoice-1",
        "organization_id": "org-1",
        "customer_id": "customer-1",
        "invoice_number": "INV-001",
        "invoice_date": date(2026, 11, 1),
        "due_date": date(2026, 11, 30),
        "currency_code": "XAF",
        "subtotal": Decimal("100.00"),
        "tax_amount": Decimal("19.25"),
        "total_amount": Decimal("119.25"),
        "status": CustomerInvoiceStatus.DRAFT,
        "issued_at": None,
        "issued_by": None,
        "created_by": "creator-1",
        "updated_by": "creator-1",
        "created_at": None,
        "updated_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def make_service(invoice=None, customer=None):
    service = CustomerInvoiceService.__new__(CustomerInvoiceService)
    service.session = SimpleNamespace(
        scalar=AsyncMock(return_value=customer),
        flush=AsyncMock(),
        refresh=AsyncMock(),
        commit=AsyncMock(),
        rollback=AsyncMock(),
        add=lambda value: None,
    )
    service.repository = SimpleNamespace(
        get=AsyncMock(return_value=invoice),
        get_for_update=AsyncMock(return_value=invoice),
        add=lambda value: None,
        list=AsyncMock(return_value=[]),
        sum_allocated_for_invoice=AsyncMock(return_value=Decimal("0.00")),
        list_with_allocated=AsyncMock(return_value=[]),
    )
    service.audit_repository = SimpleNamespace(append=AsyncMock())
    return service


def valid_invoice():
    return CustomerInvoiceCreate(
        customer_id="customer-1",
        invoice_number="INV-001",
        invoice_date=date(2026, 11, 1),
        due_date=date(2026, 11, 30),
        currency_code="XAF",
        subtotal=Decimal("100.00"),
        tax_amount=Decimal("19.25"),
        total_amount=Decimal("119.25"),
    )


@pytest.mark.asyncio
async def test_create_rejects_customer_not_found_in_current_tenant():
    service = make_service(customer=None)
    with pytest.raises(HTTPException) as error:
        await service.create("org-1", "creator-1", valid_invoice())
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_create_rejects_inactive_customer():
    service = make_service(customer=SimpleNamespace(is_active=False))
    with pytest.raises(HTTPException) as error:
        await service.create("org-1", "creator-1", valid_invoice())
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_issued_invoice_is_immutable():
    service = make_service(invoice=invoice_entity(status=CustomerInvoiceStatus.ISSUED))
    with pytest.raises(HTTPException) as error:
        await service.update(
            "org-1", "invoice-1", "manager-1",
            CustomerInvoiceUpdate(invoice_number="INV-002"),
        )
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_creator_cannot_issue_own_invoice():
    service = make_service(invoice=invoice_entity())
    with pytest.raises(HTTPException) as error:
        await service.issue("org-1", "invoice-1", "creator-1")
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_another_user_can_issue_and_audit_invoice():
    invoice = invoice_entity()
    service = make_service(invoice=invoice)
    result = await service.issue("org-1", "invoice-1", "issuer-1")
    assert result.status == CustomerInvoiceStatus.ISSUED
    assert result.issued_by == "issuer-1"
    assert result.issued_at is not None and result.issued_at.tzinfo is not None
    service.audit_repository.append.assert_awaited_once()
    service.session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_invoice_balance_is_not_reported_before_issue():
    invoice = invoice_entity()
    result = CustomerInvoiceService._balance_payload(invoice, Decimal("0.00"))
    assert result["allocated_amount"] == Decimal("0.00")
    assert result["outstanding_amount"] is None
    assert result["allocation_status"] == "NOT_ISSUED"


@pytest.mark.asyncio
async def test_invoice_balance_reports_partial_settlement():
    invoice = invoice_entity(status=CustomerInvoiceStatus.ISSUED)
    result = CustomerInvoiceService._balance_payload(invoice, Decimal("30.00"))
    assert result["allocated_amount"] == Decimal("30.00")
    assert result["outstanding_amount"] == Decimal("89.25")
    assert result["allocation_status"] == "PARTIALLY_ALLOCATED"


@pytest.mark.asyncio
async def test_invoice_balance_reports_fully_allocated():
    invoice = invoice_entity(status=CustomerInvoiceStatus.ISSUED)
    result = CustomerInvoiceService._balance_payload(invoice, Decimal("119.25"))
    assert result["allocated_amount"] == Decimal("119.25")
    assert result["outstanding_amount"] == Decimal("0.00")
    assert result["allocation_status"] == "FULLY_ALLOCATED"


@pytest.mark.asyncio
async def test_get_with_balance_is_tenant_scoped_and_reads_allocations():
    service = make_service(invoice=invoice_entity(status=CustomerInvoiceStatus.ISSUED))
    service.repository.sum_allocated_for_invoice = AsyncMock(return_value=Decimal("30.00"))

    result = await service.get_with_balance("org-1", "invoice-1")

    assert result["outstanding_amount"] == Decimal("89.25")
    assert result["allocation_status"] == "PARTIALLY_ALLOCATED"
    service.repository.get.assert_awaited_once_with("org-1", "invoice-1")
    service.repository.sum_allocated_for_invoice.assert_awaited_once_with("org-1", "invoice-1")


@pytest.mark.asyncio
async def test_list_with_balance_uses_tenant_and_invoice_filters():
    invoice = invoice_entity(status=CustomerInvoiceStatus.ISSUED)
    service = make_service()
    service.repository.list_with_allocated = AsyncMock(return_value=[(invoice, Decimal("119.25"))])

    result = await service.list_with_balance(
        "org-1",
        skip=0,
        limit=10,
        customer_id="customer-1",
        invoice_status=CustomerInvoiceStatus.ISSUED,
        due_before=date(2026, 11, 30),
    )

    assert result[0]["allocation_status"] == "FULLY_ALLOCATED"
    assert result[0]["outstanding_amount"] == Decimal("0.00")
    service.repository.list_with_allocated.assert_awaited_once_with(
        "org-1",
        skip=0,
        limit=10,
        customer_id="customer-1",
        status=CustomerInvoiceStatus.ISSUED,
        due_before=date(2026, 11, 30),
    )


@pytest.mark.asyncio
async def test_accounting_entry_uses_explicit_accounts_and_persists_source_link(monkeypatch):
    invoice = invoice_entity(status=CustomerInvoiceStatus.ISSUED, issued_by="issuer-1")
    service = make_service(invoice=invoice)
    captured = {}
    entry = SimpleNamespace(id="draft-journal", created_by="accountant-2", fiscal_period_id="period-1")

    class FakeJournalEntryService:
        def __init__(self, session):
            captured["session"] = session

        @staticmethod
        def _request_hash(data):
            return "b" * 64

        async def create(self, organization_id, actor_id, data, *, commit=True):
            captured.update(organization_id=organization_id, actor_id=actor_id, data=data, commit=commit)
            return entry

        async def get(self, organization_id, entry_id):
            captured["get"] = (organization_id, entry_id)
            return entry

    monkeypatch.setattr(
        "app.services.invoicing.customer_invoice_service.JournalEntryService",
        FakeJournalEntryService,
    )
    service.session.scalar = AsyncMock(side_effect=["XAF", SimpleNamespace(id="period-1"), None])
    service.session.add = lambda value: captured.update(source_link=value)

    result = await service.create_accounting_entry(
        "org-1",
        "accountant-2",
        "invoice-1",
        CustomerInvoiceAccountingEntryCreate(
            fiscal_period_id="period-1",
            receivable_account_id="account-receivable",
            revenue_account_id="account-revenue",
            tax_account_id="account-tax",
        ),
    )

    assert result is entry
    data = captured["data"]
    assert data.entry_date == invoice.invoice_date
    assert data.idempotency_key == "customer-invoice:invoice-1:recognition:v1"
    assert [line.account_id for line in data.lines] == [
        "account-receivable", "account-revenue", "account-tax"
    ]
    assert sum(line.debit for line in data.lines) == invoice.total_amount
    assert sum(line.credit for line in data.lines) == invoice.subtotal + invoice.tax_amount
    assert captured["commit"] is False
    assert captured["get"] == ("org-1", "draft-journal")
    assert captured["source_link"].invoice_id == "invoice-1"
    assert captured["source_link"].journal_entry_id == "draft-journal"
    assert captured["source_link"].receivable_account_id == "account-receivable"
    assert captured["source_link"].revenue_account_id == "account-revenue"
    assert captured["source_link"].tax_account_id == "account-tax"
    assert captured["source_link"].request_hash == "b" * 64
    assert captured["source_link"].version_number == 1
    service.session.commit.assert_awaited_once()
    service.audit_repository.append.assert_awaited_once()


@pytest.mark.asyncio
async def test_accounting_entry_requires_issued_invoice():
    service = make_service(invoice=invoice_entity(status=CustomerInvoiceStatus.DRAFT))
    from app.schemas.invoicing.customer_invoice import CustomerInvoiceAccountingEntryCreate

    with pytest.raises(HTTPException) as error:
        await service.create_accounting_entry(
            "org-1", "accountant-2", "invoice-1",
            CustomerInvoiceAccountingEntryCreate(
                fiscal_period_id="period-1",
                receivable_account_id="ar",
                revenue_account_id="revenue",
                tax_account_id="tax",
            ),
        )
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_accounting_entry_requires_tax_account_when_tax_is_positive():
    service = make_service(invoice=invoice_entity(status=CustomerInvoiceStatus.ISSUED))
    from app.schemas.invoicing.customer_invoice import CustomerInvoiceAccountingEntryCreate

    with pytest.raises(HTTPException) as error:
        await service.create_accounting_entry(
            "org-1", "accountant-2", "invoice-1",
            CustomerInvoiceAccountingEntryCreate(
                fiscal_period_id="period-1",
                receivable_account_id="ar",
                revenue_account_id="revenue",
            ),
        )
    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_accounting_entry_rejects_reused_account_mapping():
    service = make_service(invoice=invoice_entity(status=CustomerInvoiceStatus.ISSUED))
    from app.schemas.invoicing.customer_invoice import CustomerInvoiceAccountingEntryCreate

    with pytest.raises(HTTPException) as error:
        await service.create_accounting_entry(
            "org-1", "accountant-2", "invoice-1",
            CustomerInvoiceAccountingEntryCreate(
                fiscal_period_id="period-1",
                receivable_account_id="same",
                revenue_account_id="same",
                tax_account_id="tax",
            ),
        )
    assert error.value.status_code == 422


@pytest.mark.asyncio
async def test_list_passes_tenant_and_filter_parameters():
    service = make_service()
    await service.list(
        "org-1", skip=5, limit=15, customer_id="customer-1",
        invoice_status=CustomerInvoiceStatus.ISSUED, due_before=date(2026, 11, 30),
    )
    service.repository.list.assert_awaited_once_with(
        "org-1", skip=5, limit=15, customer_id="customer-1",
        status=CustomerInvoiceStatus.ISSUED, due_before=date(2026, 11, 30),
    )
