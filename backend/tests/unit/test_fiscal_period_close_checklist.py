from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.core.enums.accounting import FiscalPeriodStatus
from app.models import Organization
from app.models.audit.audit_log import AuditLog
from app.models.accounting.account import Account
from app.models.customer import Customer
from app.models.customer_invoice import CustomerInvoice, CustomerInvoiceStatus
from app.models.customer_invoice_journal_entry import CustomerInvoiceJournalEntry
from app.models.customer_receipt import CustomerReceipt
from app.models.customer_receipt_allocation import CustomerReceiptAllocation
from app.models.customer_receipt_allocation_reversal import CustomerReceiptAllocationReversal
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.fiscal_year import FiscalYear
from app.models.accounting.journal_entry import JournalEntry, JournalEntryLine, JournalEntryStatus
from app.models.accounting.ledger_posting import LedgerPosting
from app.models.supplier import Supplier
from app.models.supplier_invoice import SupplierInvoice, SupplierInvoiceStatus
from app.models.supplier_invoice_accounting_coding import SupplierInvoiceAccountingCoding
from app.models.supplier_invoice_journal_draft import SupplierInvoiceJournalDraft
from app.models.user import User
from app.schemas.accounting.fiscal_period import FiscalPeriodCloseChecklistResponse
from app.services.accounting.fiscal_period_service import FiscalPeriodService


async def _seed_posted_invoice(
    db_session,
    *,
    organization_id: str,
    invoice: SupplierInvoice,
    coding_id: str,
    journal_id: str,
    period: FiscalPeriod,
    creator: User,
    approver: User,
    coding_creator: User,
    coding_reviewer: User,
    journal_creator: User,
    journal_poster: User,
    debit_account: Account,
    payable_account: Account,
    amount: Decimal,
) -> None:
    db_session.add(
        SupplierInvoiceAccountingCoding(
            id=coding_id,
            organization_id=organization_id,
            invoice_id=invoice.id,
            version=1,
            currency_code_snapshot=invoice.currency_code,
            subtotal_snapshot=invoice.subtotal,
            tax_amount_snapshot=invoice.tax_amount,
            total_amount_snapshot=invoice.total_amount,
            payable_account_id=payable_account.id,
            tax_component_account_id=None,
            status="APPROVED",
            idempotency_key=f"coding-{coding_id}",
            request_hash="a" * 64,
            created_by=coding_creator.id,
            decided_by=coding_reviewer.id,
            decided_at=datetime(invoice.invoice_date.year, invoice.invoice_date.month, invoice.invoice_date.day, 10, 0, tzinfo=timezone.utc),
        )
    )
    journal = JournalEntry(
        id=journal_id,
        organization_id=organization_id,
        fiscal_period_id=period.id,
        entry_date=period.start_date + (period.end_date - period.start_date) // 2,
        description=f"Posted supplier invoice fixture {invoice.invoice_number}",
        idempotency_key=f"journal-{journal_id}",
        idempotency_hash="b" * 64,
        status=JournalEntryStatus.POSTED,
        created_by=journal_creator.id,
        posted_at=datetime(period.start_date.year, period.start_date.month, period.start_date.day, 12, 0, tzinfo=timezone.utc),
        posted_by=journal_poster.id,
    )
    db_session.add(journal)
    await db_session.flush()

    debit_line = JournalEntryLine(
        id=f"{journal_id}-debit-line",
        journal_entry_id=journal.id,
        line_number=1,
        account_id=debit_account.id,
        debit=amount,
        credit=Decimal("0.00"),
    )
    credit_line = JournalEntryLine(
        id=f"{journal_id}-credit-line",
        journal_entry_id=journal.id,
        line_number=2,
        account_id=payable_account.id,
        debit=Decimal("0.00"),
        credit=amount,
    )
    db_session.add_all([debit_line, credit_line])
    await db_session.flush()

    db_session.add_all(
        [
            LedgerPosting(
                id=f"{journal_id}-debit-posting",
                organization_id=organization_id,
                fiscal_period_id=period.id,
                journal_entry_id=journal.id,
                journal_entry_line_id=debit_line.id,
                account_id=debit_account.id,
                posting_date=journal.entry_date,
                line_number=1,
                debit=amount,
                credit=Decimal("0.00"),
            ),
            LedgerPosting(
                id=f"{journal_id}-credit-posting",
                organization_id=organization_id,
                fiscal_period_id=period.id,
                journal_entry_id=journal.id,
                journal_entry_line_id=credit_line.id,
                account_id=payable_account.id,
                posting_date=journal.entry_date,
                line_number=2,
                debit=Decimal("0.00"),
                credit=amount,
            ),
            SupplierInvoiceJournalDraft(
                id=f"{journal_id}-source-link",
                organization_id=organization_id,
                invoice_id=invoice.id,
                coding_id=coding_id,
                journal_entry_id=journal.id,
                idempotency_key=f"source-link-{journal_id}",
                request_hash="c" * 64,
                created_by=journal_creator.id,
            ),
        ]
    )


@pytest.mark.asyncio
async def test_close_checklist_reports_ap_review_items_without_changing_ledger_gate(db_session):
    organization_id = "org-period-close-checklist"
    organization = Organization(id=organization_id, name="Checklist fixture")
    creator = User(
        id="close-checklist-creator",
        email="close-checklist-creator@example.invalid",
        hashed_password="test-only-hash",
    )
    approver = User(
        id="close-checklist-approver",
        email="close-checklist-approver@example.invalid",
        hashed_password="test-only-hash",
    )
    coding_creator = User(
        id="close-checklist-coding-creator",
        email="close-checklist-coding-creator@example.invalid",
        hashed_password="test-only-hash",
    )
    coding_reviewer = User(
        id="close-checklist-coding-reviewer",
        email="close-checklist-coding-reviewer@example.invalid",
        hashed_password="test-only-hash",
    )
    journal_creator = User(
        id="close-checklist-journal-creator",
        email="close-checklist-journal-creator@example.invalid",
        hashed_password="test-only-hash",
    )
    journal_poster = User(
        id="close-checklist-journal-poster",
        email="close-checklist-journal-poster@example.invalid",
        hashed_password="test-only-hash",
    )
    supplier = Supplier(
        id="close-checklist-supplier",
        organization_id=organization_id,
        code="CHECKLIST-SUPPLIER",
        legal_name="Checklist supplier fixture",
        created_by=creator.id,
        updated_by=creator.id,
    )
    year = FiscalYear(
        id="close-checklist-year",
        organization_id=organization_id,
        name="2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
    )
    january = FiscalPeriod(
        id="close-checklist-january",
        organization_id=organization_id,
        fiscal_year_id=year.id,
        name="January",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
    )
    february = FiscalPeriod(
        id="close-checklist-february",
        organization_id=organization_id,
        fiscal_year_id=year.id,
        name="February",
        start_date=date(2026, 2, 1),
        end_date=date(2026, 2, 28),
    )
    debit_account = Account(
        id="close-checklist-expense",
        organization_id=organization_id,
        code="CHK-EXP",
        name="Checklist expense fixture",
        account_type="OPERATING_BUCKET",
    )
    payable_account = Account(
        id="close-checklist-payable",
        organization_id=organization_id,
        code="CHK-AP",
        name="Checklist payable fixture",
        account_type="PAYABLE_BUCKET",
    )
    db_session.add_all(
        [organization, creator, approver, coding_creator, coding_reviewer, journal_creator, journal_poster, supplier, year, january, february, debit_account, payable_account]
    )
    await db_session.flush()

    def invoice(invoice_id: str, number: str, invoice_date: date, status: SupplierInvoiceStatus):
        approved = status == SupplierInvoiceStatus.APPROVED
        return SupplierInvoice(
            id=invoice_id,
            organization_id=organization_id,
            supplier_id=supplier.id,
            invoice_number=number,
            invoice_date=invoice_date,
            due_date=invoice_date.replace(day=min(invoice_date.day + 5, 28)),
            currency_code="XAF",
            subtotal=Decimal("100.00"),
            tax_amount=Decimal("0.00"),
            total_amount=Decimal("100.00"),
            description=number,
            status=status,
            created_by=creator.id,
            updated_by=creator.id,
            approved_by=approver.id if approved else None,
            approved_at=datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc) if approved else None,
        )

    draft_invoice = invoice(
        "close-checklist-draft-invoice",
        "CHK-DRAFT",
        date(2026, 1, 10),
        SupplierInvoiceStatus.DRAFT,
    )
    approved_without_journal = invoice(
        "close-checklist-unposted-invoice",
        "CHK-UNPOSTED",
        date(2026, 1, 11),
        SupplierInvoiceStatus.APPROVED,
    )
    posted_inside = invoice(
        "close-checklist-posted-inside-invoice",
        "CHK-POSTED-IN",
        date(2026, 1, 12),
        SupplierInvoiceStatus.APPROVED,
    )
    posted_outside = invoice(
        "close-checklist-posted-outside-invoice",
        "CHK-POSTED-OUT",
        date(2026, 1, 13),
        SupplierInvoiceStatus.APPROVED,
    )
    cancelled_invoice = invoice(
        "close-checklist-cancelled-invoice",
        "CHK-CANCELLED",
        date(2026, 1, 14),
        SupplierInvoiceStatus.CANCELLED,
    )
    outside_invoice = invoice(
        "close-checklist-outside-invoice",
        "CHK-OUTSIDE",
        date(2026, 2, 2),
        SupplierInvoiceStatus.APPROVED,
    )
    other_organization = Organization(id="org-period-close-checklist-other", name="Other tenant fixture")
    other_creator = User(
        id="close-checklist-other-creator",
        email="close-checklist-other-creator@example.invalid",
        hashed_password="test-only-hash",
    )
    other_supplier = Supplier(
        id="close-checklist-other-supplier",
        organization_id=other_organization.id,
        code="OTHER-CHECKLIST-SUPPLIER",
        legal_name="Other tenant supplier fixture",
        created_by=other_creator.id,
        updated_by=other_creator.id,
    )
    other_tenant_invoice = SupplierInvoice(
        id="close-checklist-other-invoice",
        organization_id=other_organization.id,
        supplier_id=other_supplier.id,
        invoice_number="OTHER-CHK-DRAFT",
        invoice_date=date(2026, 1, 20),
        due_date=date(2026, 1, 25),
        currency_code="XAF",
        subtotal=Decimal("50.00"),
        tax_amount=Decimal("0.00"),
        total_amount=Decimal("50.00"),
        description="Other tenant invoice fixture",
        status=SupplierInvoiceStatus.DRAFT,
        created_by=other_creator.id,
        updated_by=other_creator.id,
    )
    db_session.add_all(
        [
            draft_invoice,
            approved_without_journal,
            posted_inside,
            posted_outside,
            cancelled_invoice,
            outside_invoice,
            other_organization,
            other_creator,
            other_supplier,
            other_tenant_invoice,
        ]
    )
    await db_session.flush()

    await _seed_posted_invoice(
        db_session,
        organization_id=organization_id,
        invoice=posted_inside,
        coding_id="close-checklist-coding-inside",
        journal_id="close-checklist-journal-inside",
        period=january,
        creator=creator,
        approver=approver,
        coding_creator=coding_creator,
        coding_reviewer=coding_reviewer,
        journal_creator=journal_creator,
        journal_poster=journal_poster,
        debit_account=debit_account,
        payable_account=payable_account,
        amount=Decimal("100.00"),
    )
    await _seed_posted_invoice(
        db_session,
        organization_id=organization_id,
        invoice=posted_outside,
        coding_id="close-checklist-coding-outside",
        journal_id="close-checklist-journal-outside",
        period=february,
        creator=creator,
        approver=approver,
        coding_creator=coding_creator,
        coding_reviewer=coding_reviewer,
        journal_creator=journal_creator,
        journal_poster=journal_poster,
        debit_account=debit_account,
        payable_account=payable_account,
        amount=Decimal("100.00"),
    )
    await db_session.commit()

    audit_count_before = await db_session.scalar(select(func.count(AuditLog.id)))
    checklist = await FiscalPeriodService(db_session).close_checklist(organization_id, january.id)
    audit_count_after = await db_session.scalar(select(func.count(AuditLog.id)))
    response = FiscalPeriodCloseChecklistResponse.model_validate(checklist)
    checks = {check.code: check for check in response.checks}

    assert response.ledger_gate_passed is True
    assert response.review_required is True
    assert checks["UNPOSTED_JOURNAL_ENTRIES"].passed is True
    assert checks["LEDGER_POSTING_RECONCILIATION"].passed is True
    assert checks["TRIAL_BALANCE"].passed is True
    assert checks["DRAFT_SUPPLIER_INVOICES"].count == 1
    assert checks["APPROVED_SUPPLIER_INVOICES_WITHOUT_POSTED_JOURNAL"].count == 1
    assert checks["APPROVED_SUPPLIER_INVOICES_POSTED_OUTSIDE_PERIOD"].count == 1
    assert all(check.blocks_close for check in response.checks if check.severity == "BLOCKER")
    assert all(not check.blocks_close for check in response.checks if check.severity == "REVIEW")
    assert january.status == FiscalPeriodStatus.OPEN
    assert audit_count_after == audit_count_before


@pytest.mark.asyncio
async def test_close_checklist_has_no_review_items_when_period_has_no_supplier_invoice_exceptions(db_session):
    organization_id = "org-period-close-checklist-clear"
    db_session.add(
        Organization(id=organization_id, name="Checklist clear fixture")
    )
    year = FiscalYear(
        id="close-checklist-clear-year",
        organization_id=organization_id,
        name="2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
    )
    period = FiscalPeriod(
        id="close-checklist-clear-period",
        organization_id=organization_id,
        fiscal_year_id=year.id,
        name="January",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
    )
    db_session.add_all([year, period])
    await db_session.commit()

    checklist = await FiscalPeriodService(db_session).close_checklist(organization_id, period.id)

    assert checklist["ledger_gate_passed"] is True
    assert checklist["review_required"] is False
    assert all(check["passed"] for check in checklist["checks"])


def test_close_checklist_route_is_registered():
    from app.main import app

    expected_path = "/api/v1/accounting/fiscal-periods/{period_id}/close-checklist"
    assert any(route.path == expected_path for route in app.routes)


@pytest.mark.asyncio
async def test_close_checklist_reports_ar_draft_invoices_and_net_unapplied_receipts(
    db_session,
):
    organization_id = "org-period-close-checklist-ar"
    creator = User(
        id="close-checklist-ar-creator",
        email="close-checklist-ar-creator@example.invalid",
        hashed_password="test-only-hash",
    )
    issuer = User(
        id="close-checklist-ar-issuer",
        email="close-checklist-ar-issuer@example.invalid",
        hashed_password="test-only-hash",
    )
    reverser = User(
        id="close-checklist-ar-reverser",
        email="close-checklist-ar-reverser@example.invalid",
        hashed_password="test-only-hash",
    )
    organization = Organization(id=organization_id, name="AR close checklist fixture")
    customer = Customer(
        id="close-checklist-ar-customer",
        organization_id=organization_id,
        code="AR-CHECKLIST",
        legal_name="AR close checklist customer fixture",
        created_by=creator.id,
        updated_by=creator.id,
    )
    year = FiscalYear(
        id="close-checklist-ar-year",
        organization_id=organization_id,
        name="2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
    )
    period = FiscalPeriod(
        id="close-checklist-ar-january",
        organization_id=organization_id,
        fiscal_year_id=year.id,
        name="January",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
    )

    def customer_invoice(invoice_id: str, invoice_date: date, status: CustomerInvoiceStatus):
        issued = status == CustomerInvoiceStatus.ISSUED
        return CustomerInvoice(
            id=invoice_id,
            organization_id=organization_id,
            customer_id=customer.id,
            invoice_number=invoice_id,
            invoice_date=invoice_date,
            due_date=invoice_date.replace(day=min(invoice_date.day + 5, 28)),
            currency_code="XAF",
            subtotal=Decimal("100.00"),
            tax_amount=Decimal("0.00"),
            total_amount=Decimal("100.00"),
            status=status,
            issued_at=datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc) if issued else None,
            issued_by=issuer.id if issued else None,
            created_by=creator.id,
            updated_by=issuer.id if issued else creator.id,
        )

    draft_invoice = customer_invoice(
        "close-checklist-ar-draft-invoice",
        date(2026, 1, 10),
        CustomerInvoiceStatus.DRAFT,
    )
    reversed_invoice = customer_invoice(
        "close-checklist-ar-reversed-invoice",
        date(2026, 1, 11),
        CustomerInvoiceStatus.ISSUED,
    )
    fully_allocated_invoice = customer_invoice(
        "close-checklist-ar-full-invoice",
        date(2026, 1, 12),
        CustomerInvoiceStatus.ISSUED,
    )
    partially_allocated_invoice = customer_invoice(
        "close-checklist-ar-partial-invoice",
        date(2026, 1, 13),
        CustomerInvoiceStatus.ISSUED,
    )

    unallocated_receipt = CustomerReceipt(
        id="close-checklist-ar-unallocated-receipt",
        organization_id=organization_id,
        customer_id=customer.id,
        receipt_number="AR-UNALLOCATED",
        receipt_date=date(2026, 1, 15),
        currency_code="XAF",
        amount=Decimal("100.00"),
        created_by=creator.id,
    )
    reversed_receipt = CustomerReceipt(
        id="close-checklist-ar-reversed-receipt",
        organization_id=organization_id,
        customer_id=customer.id,
        receipt_number="AR-REVERSED",
        receipt_date=date(2026, 1, 16),
        currency_code="XAF",
        amount=Decimal("100.00"),
        created_by=creator.id,
    )
    fully_allocated_receipt = CustomerReceipt(
        id="close-checklist-ar-full-receipt",
        organization_id=organization_id,
        customer_id=customer.id,
        receipt_number="AR-FULL",
        receipt_date=date(2026, 1, 17),
        currency_code="XAF",
        amount=Decimal("100.00"),
        created_by=creator.id,
    )
    partially_allocated_receipt = CustomerReceipt(
        id="close-checklist-ar-partial-receipt",
        organization_id=organization_id,
        customer_id=customer.id,
        receipt_number="AR-PARTIAL",
        receipt_date=date(2026, 1, 18),
        currency_code="XAF",
        amount=Decimal("100.00"),
        created_by=creator.id,
    )
    outside_period_receipt = CustomerReceipt(
        id="close-checklist-ar-outside-receipt",
        organization_id=organization_id,
        customer_id=customer.id,
        receipt_number="AR-OUTSIDE",
        receipt_date=date(2026, 2, 1),
        currency_code="XAF",
        amount=Decimal("50.00"),
        created_by=creator.id,
    )

    def allocation(
        allocation_id: str,
        receipt: CustomerReceipt,
        invoice: CustomerInvoice,
        amount: str,
    ):
        return CustomerReceiptAllocation(
            id=allocation_id,
            organization_id=organization_id,
            receipt_id=receipt.id,
            invoice_id=invoice.id,
            customer_id=customer.id,
            amount=Decimal(amount),
            idempotency_key=f"key-{allocation_id}",
            idempotency_hash="a" * 64,
            allocated_by=creator.id,
            allocated_at=datetime(2026, 1, 20, 10, 0, tzinfo=timezone.utc),
        )

    reversed_allocation = allocation(
        "close-checklist-ar-reversed-allocation",
        reversed_receipt,
        reversed_invoice,
        "100.00",
    )
    fully_allocated = allocation(
        "close-checklist-ar-full-allocation",
        fully_allocated_receipt,
        fully_allocated_invoice,
        "100.00",
    )
    partially_allocated = allocation(
        "close-checklist-ar-partial-allocation",
        partially_allocated_receipt,
        partially_allocated_invoice,
        "40.00",
    )
    reversal = CustomerReceiptAllocationReversal(
        id="close-checklist-ar-allocation-reversal",
        organization_id=organization_id,
        allocation_id=reversed_allocation.id,
        receipt_id=reversed_receipt.id,
        invoice_id=reversed_invoice.id,
        customer_id=customer.id,
        amount=Decimal("100.00"),
        reason="Test reversal; allocation remains in history",
        reversed_by=reverser.id,
        reversed_at=datetime(2026, 1, 21, 10, 0, tzinfo=timezone.utc),
    )

    db_session.add_all(
        [
            organization,
            creator,
            issuer,
            reverser,
            customer,
            year,
            period,
            draft_invoice,
            reversed_invoice,
            fully_allocated_invoice,
            partially_allocated_invoice,
            unallocated_receipt,
            reversed_receipt,
            fully_allocated_receipt,
            partially_allocated_receipt,
            outside_period_receipt,
            reversed_allocation,
            fully_allocated,
            partially_allocated,
            reversal,
        ]
    )
    await db_session.commit()

    checklist = await FiscalPeriodService(db_session).close_checklist(
        organization_id,
        period.id,
    )
    response = FiscalPeriodCloseChecklistResponse.model_validate(checklist)
    checks = {check.code: check for check in response.checks}

    assert response.ledger_gate_passed is True
    assert response.review_required is True
    assert checks["DRAFT_CUSTOMER_INVOICES"].count == 1
    assert checks["CUSTOMER_RECEIPTS_WITH_UNAPPLIED_BALANCE"].count == 3
    assert checks["DRAFT_CUSTOMER_INVOICES"].scope == "ACCOUNTS_RECEIVABLE"
    assert checks["CUSTOMER_RECEIPTS_WITH_UNAPPLIED_BALANCE"].scope == "ACCOUNTS_RECEIVABLE"
    assert checks["DRAFT_CUSTOMER_INVOICES"].blocks_close is False
    assert checks["CUSTOMER_RECEIPTS_WITH_UNAPPLIED_BALANCE"].blocks_close is False
    assert all(check.passed for check in response.checks if check.severity == "BLOCKER")



@pytest.mark.asyncio
async def test_close_checklist_reports_issued_customer_invoice_journal_provenance(db_session):
    organization_id = "org-close-ar-provenance"
    creator = User(id="close-ar-prov-creator", email="close-ar-prov-creator@example.invalid", hashed_password="test-only-hash")
    issuer = User(id="close-ar-prov-issuer", email="close-ar-prov-issuer@example.invalid", hashed_password="test-only-hash")
    journal_creator = User(id="close-ar-prov-journal-creator", email="close-ar-prov-journal-creator@example.invalid", hashed_password="test-only-hash")
    poster = User(id="close-ar-prov-poster", email="close-ar-prov-poster@example.invalid", hashed_password="test-only-hash")
    organization = Organization(id=organization_id, name="AR provenance close fixture", functional_currency_code="XAF")
    customer = Customer(
        id="close-ar-prov-customer",
        organization_id=organization_id,
        code="AR-PROV",
        legal_name="AR provenance fixture customer",
        created_by=creator.id,
        updated_by=creator.id,
    )
    year = FiscalYear(
        id="close-ar-prov-year",
        organization_id=organization_id,
        name="2026",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
    )
    january = FiscalPeriod(
        id="close-ar-prov-january",
        organization_id=organization_id,
        fiscal_year_id=year.id,
        name="January",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 1, 31),
    )
    february = FiscalPeriod(
        id="close-ar-prov-february",
        organization_id=organization_id,
        fiscal_year_id=year.id,
        name="February",
        start_date=date(2026, 2, 1),
        end_date=date(2026, 2, 28),
    )
    receivable = Account(
        id="close-ar-prov-receivable",
        organization_id=organization_id,
        code="AR-PROV-1",
        name="AR provenance receivable fixture",
        account_type="ASSET",
        level=1,
        path="/",
    )
    revenue = Account(
        id="close-ar-prov-revenue",
        organization_id=organization_id,
        code="AR-PROV-2",
        name="AR provenance revenue fixture",
        account_type="REVENUE",
        level=1,
        path="/",
    )

    def invoice(invoice_id, invoice_date, invoice_status=CustomerInvoiceStatus.ISSUED):
        issued = invoice_status == CustomerInvoiceStatus.ISSUED
        return CustomerInvoice(
            id=invoice_id,
            organization_id=organization_id,
            customer_id=customer.id,
            invoice_number=invoice_id.upper(),
            invoice_date=invoice_date,
            due_date=date(2026, 2, 28),
            currency_code="XAF",
            subtotal=Decimal("100.00"),
            tax_amount=Decimal("0.00"),
            total_amount=Decimal("100.00"),
            status=invoice_status,
            issued_at=datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc) if issued else None,
            issued_by=issuer.id if issued else None,
            created_by=creator.id,
            updated_by=issuer.id if issued else creator.id,
        )

    unlinked = invoice("close-ar-prov-unlinked", date(2026, 1, 10))
    linked_draft = invoice("close-ar-prov-linked-draft", date(2026, 1, 11))
    posted_outside = invoice("close-ar-prov-posted-outside", date(2026, 1, 12))
    posted_inside = invoice("close-ar-prov-posted-inside", date(2026, 1, 13))
    draft_invoice = invoice("close-ar-prov-draft-invoice", date(2026, 1, 14), CustomerInvoiceStatus.DRAFT)

    def journal(journal_id, invoice_row, period, journal_status, entry_date=None):
        posted = journal_status == JournalEntryStatus.POSTED
        return JournalEntry(
            id=journal_id,
            organization_id=organization_id,
            fiscal_period_id=period.id,
            entry_date=entry_date or invoice_row.invoice_date,
            reference=invoice_row.invoice_number,
            description="Disposable AR provenance checklist journal fixture",
            status=journal_status,
            idempotency_key=f"customer-invoice:{invoice_row.id}:recognition:v1",
            idempotency_hash="c" * 64,
            created_by=journal_creator.id,
            posted_at=datetime(2026, 1, 20, 10, 0) if posted else None,
            posted_by=poster.id if posted else None,
        )

    draft_journal = journal("close-ar-prov-draft-journal", linked_draft, january, JournalEntryStatus.DRAFT)
    outside_journal = journal(
        "close-ar-prov-outside-journal",
        posted_outside,
        february,
        JournalEntryStatus.POSTED,
        entry_date=date(2026, 2, 12),
    )
    inside_journal = journal("close-ar-prov-inside-journal", posted_inside, january, JournalEntryStatus.POSTED)

    db_session.add_all([
        organization, creator, issuer, journal_creator, poster, customer, year, january, february,
        receivable, revenue, unlinked, linked_draft, posted_outside, posted_inside, draft_invoice,
        draft_journal, outside_journal, inside_journal,
    ])
    await db_session.flush()
    db_session.add_all([
        CustomerInvoiceJournalEntry(
            id="close-ar-prov-link-draft",
            organization_id=organization_id,
            invoice_id=linked_draft.id,
            journal_entry_id=draft_journal.id,
            receivable_account_id=receivable.id,
            revenue_account_id=revenue.id,
            idempotency_key=draft_journal.idempotency_key,
            request_hash="c" * 64,
            created_by=journal_creator.id,
        ),
        CustomerInvoiceJournalEntry(
            id="close-ar-prov-link-outside",
            organization_id=organization_id,
            invoice_id=posted_outside.id,
            journal_entry_id=outside_journal.id,
            receivable_account_id=receivable.id,
            revenue_account_id=revenue.id,
            idempotency_key=outside_journal.idempotency_key,
            request_hash="c" * 64,
            created_by=journal_creator.id,
        ),
        CustomerInvoiceJournalEntry(
            id="close-ar-prov-link-inside",
            organization_id=organization_id,
            invoice_id=posted_inside.id,
            journal_entry_id=inside_journal.id,
            receivable_account_id=receivable.id,
            revenue_account_id=revenue.id,
            idempotency_key=inside_journal.idempotency_key,
            request_hash="c" * 64,
            created_by=journal_creator.id,
        ),
    ])
    await db_session.commit()

    checklist = await FiscalPeriodService(db_session).close_checklist(organization_id, january.id)
    response = FiscalPeriodCloseChecklistResponse.model_validate(checklist)
    checks = {check.code: check for check in response.checks}

    assert checks["DRAFT_CUSTOMER_INVOICES"].count == 1
    assert checks["ISSUED_CUSTOMER_INVOICES_WITHOUT_POSTED_JOURNAL"].count == 2
    assert checks["ISSUED_CUSTOMER_INVOICES_POSTED_OUTSIDE_PERIOD"].count == 1
    assert checks["ISSUED_CUSTOMER_INVOICES_WITHOUT_POSTED_JOURNAL"].blocks_close is False
    assert checks["ISSUED_CUSTOMER_INVOICES_POSTED_OUTSIDE_PERIOD"].blocks_close is False
    assert checks["ISSUED_CUSTOMER_INVOICES_WITHOUT_POSTED_JOURNAL"].scope == "ACCOUNTS_RECEIVABLE"
    assert checks["ISSUED_CUSTOMER_INVOICES_POSTED_OUTSIDE_PERIOD"].scope == "ACCOUNTS_RECEIVABLE"
