import json
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import JSON, and_, cast, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.audit.audit_context import AuditContext
from app.core.enums.accounting import FiscalPeriodStatus, FiscalYearStatus
from app.domain.accounting.fiscal_year.rules import FiscalPeriodRules
from app.domain.accounting.ledger.trial_balance_control import trial_balance_control
from app.models.accounting.account import Account
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.fiscal_period_close_run import (
    FiscalPeriodCloseRun,
    FiscalPeriodCloseRunEvent,
)
from app.models.accounting.fiscal_year import FiscalYear
from app.models.accounting.journal_entry import JournalEntry, JournalEntryLine, JournalEntryStatus
from app.models.accounting.journal_entry_reversal_event import JournalEntryReversalEvent
from app.models.accounting.ledger_posting import LedgerPosting
from app.models.customer_invoice import CustomerInvoice, CustomerInvoiceStatus
from app.models.customer_invoice_journal_entry import CustomerInvoiceJournalEntry
from app.models.customer_receipt import CustomerReceipt
from app.models.customer_receipt_allocation import CustomerReceiptAllocation
from app.models.customer_receipt_allocation_reversal import CustomerReceiptAllocationReversal
from app.models.supplier_invoice import SupplierInvoice, SupplierInvoiceStatus
from app.models.supplier_invoice_journal_draft import SupplierInvoiceJournalDraft
from app.models.supplier_payment_bank_reconciliation_event import (
    SupplierPaymentBankReconciliationEvent,
)
from app.models.supplier_payment_bank_reconciliation_ledger_link import (
    SupplierPaymentBankReconciliationLedgerLink,
)
from app.models.treasury.bank_reconciliation_event import BankReconciliationEvent
from app.models.treasury.bank_reconciliation_ledger_link import BankReconciliationLedgerLink
from app.models.treasury.bank_transaction import BankTransaction
from app.repositories.accounting.fiscal_period_repository import FiscalPeriodRepository
from app.repositories.accounting.fiscal_year_repository import FiscalYearRepository
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.schemas.accounting.fiscal_period import FiscalPeriodCreate, FiscalPeriodReopen
from app.services.accounting.ledger_service import LedgerService


class FiscalPeriodService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = FiscalPeriodRepository(session)
        self.year_repository = FiscalYearRepository(session)
        self.ledger_service = LedgerService(session)
        self.audit_repository = AuditLogRepository(session)

    async def create_fiscal_period(self, organization_id: str, data: FiscalPeriodCreate) -> FiscalPeriod:
        FiscalPeriodRules.validate_dates(data.start_date, data.end_date)
        fiscal_year = await self.session.scalar(
            select(FiscalYear)
            .where(
                FiscalYear.organization_id == organization_id,
                FiscalYear.id == data.fiscal_year_id,
            )
            .with_for_update()
        )
        if fiscal_year is None:
            raise HTTPException(status_code=404, detail="Fiscal year not found")
        if fiscal_year.status != FiscalYearStatus.OPEN:
            raise HTTPException(status_code=409, detail="Fiscal periods can only be created in an open fiscal year")
        FiscalPeriodRules.validate_within_year(data.start_date, data.end_date, fiscal_year.start_date, fiscal_year.end_date)

        overlap = await self.session.scalar(
            select(FiscalPeriod.id)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.fiscal_year_id == data.fiscal_year_id,
                FiscalPeriod.start_date <= data.end_date,
                FiscalPeriod.end_date >= data.start_date,
            )
            .limit(1)
        )
        if overlap is not None:
            raise HTTPException(status_code=409, detail="Fiscal period dates overlap an existing period")

        period = await self.repository.create(organization_id, data)
        await self.session.commit()
        await self.session.refresh(period)
        return period

    async def get_by_id(self, organization_id: str, period_id: str) -> FiscalPeriod:
        period = await self.repository.get_by_id(organization_id, period_id)
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")
        return period

    async def get_by_fiscal_year(self, organization_id: str, fiscal_year_id: str) -> list[FiscalPeriod]:
        if await self.year_repository.get_by_id(organization_id, fiscal_year_id) is None:
            raise HTTPException(status_code=404, detail="Fiscal year not found")
        return await self.repository.list_by_fiscal_year(organization_id, fiscal_year_id)

    async def close_readiness(self, organization_id: str, period_id: str) -> dict[str, object]:
        period = await self.get_by_id(organization_id, period_id)
        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(status_code=409, detail="Only an open fiscal period can be evaluated for closing")

        draft_count = int(
            await self.session.scalar(
                select(func.count(JournalEntry.id)).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.fiscal_period_id == period_id,
                    JournalEntry.status == JournalEntryStatus.DRAFT,
                )
            )
            or 0
        )

        latest_reversal_event_type = (
            select(JournalEntryReversalEvent.event_type)
            .where(
                JournalEntryReversalEvent.organization_id == organization_id,
                JournalEntryReversalEvent.journal_entry_id == JournalEntry.id,
            )
            .order_by(JournalEntryReversalEvent.sequence_number.desc())
            .limit(1)
            .scalar_subquery()
        )
        pending_journal_reversal_requests = int(
            await self.session.scalar(
                select(func.count(JournalEntry.id)).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.fiscal_period_id == period_id,
                    JournalEntry.status == JournalEntryStatus.POSTED,
                    latest_reversal_event_type == "REVERSAL_REQUESTED",
                )
            )
            or 0
        )

        reconciliation = await self.ledger_service.reconcile_postings(
            organization_id,
            fiscal_period_id=period_id,
            start_date=period.start_date,
            end_date=period.end_date,
        )
        rows = await self.ledger_service.trial_balance(
            organization_id,
            fiscal_period_id=period_id,
            start_date=period.start_date,
            end_date=period.end_date,
        )
        balance_control = trial_balance_control(rows)

        ledger_reconciled = bool(reconciliation["is_reconciled"])
        ledger_balanced = bool(balance_control["is_balanced"])
        ready_to_close = (
            draft_count == 0
            and pending_journal_reversal_requests == 0
            and ledger_reconciled
            and ledger_balanced
        )

        return {
            "period_id": period.id,
            "organization_id": organization_id,
            "status": period.status,
            "draft_journal_entries": draft_count,
            "pending_journal_reversal_requests": pending_journal_reversal_requests,
            "ledger_reconciled": ledger_reconciled,
            "ledger_balanced": ledger_balanced,
            "ready_to_close": ready_to_close,
            "reconciliation": reconciliation,
            "balance_control": balance_control,
        }

    async def close_checklist(self, organization_id: str, period_id: str) -> dict[str, object]:
        """Return all close controls from one database statement snapshot.

        PostgreSQL READ COMMITTED assigns one MVCC snapshot to this SELECT. Keeping
        the period, ledger, AP and Treasury reads in the same statement prevents
        the checklist from combining counts observed before and after concurrent
        commits. This is a statement-level snapshot, not a persisted close run.
        """
        dialect = self.session.get_bind().dialect.name
        if dialect not in {"postgresql", "sqlite"}:
            raise RuntimeError(
                f"Single-statement close checklist JSON aggregation is unsupported for {dialect}"
            )

        def aggregate_ids(expression):
            if dialect == "postgresql":
                return cast(
                    func.coalesce(
                        func.json_agg(expression),
                        cast(literal("[]"), JSON),
                    ),
                    JSON,
                )
            return func.coalesce(func.json_group_array(expression), literal("[]"))

        def decode_ids(value) -> list[str]:
            if value is None:
                return []
            if isinstance(value, str):
                decoded = json.loads(value)
                return [str(item) for item in decoded]
            return [str(item) for item in value]

        draft_count = (
            select(func.count(JournalEntry.id))
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.fiscal_period_id == FiscalPeriod.id,
                JournalEntry.status == JournalEntryStatus.DRAFT,
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )

        latest_reversal_event_type = (
            select(JournalEntryReversalEvent.event_type)
            .where(
                JournalEntryReversalEvent.organization_id == organization_id,
                JournalEntryReversalEvent.journal_entry_id == JournalEntry.id,
            )
            .order_by(JournalEntryReversalEvent.sequence_number.desc())
            .limit(1)
            .correlate(JournalEntry)
            .scalar_subquery()
        )
        pending_journal_reversal_requests = (
            select(func.count(JournalEntry.id))
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.fiscal_period_id == FiscalPeriod.id,
                JournalEntry.status == JournalEntryStatus.POSTED,
                latest_reversal_event_type == "REVERSAL_REQUESTED",
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )

        expected_lines = (
            select(
                JournalEntryLine.id.label("line_id"),
                JournalEntryLine.account_id,
                JournalEntryLine.debit,
                JournalEntryLine.credit,
                JournalEntry.fiscal_period_id,
            )
            .join(JournalEntry, JournalEntry.id == JournalEntryLine.journal_entry_id)
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.status.in_((JournalEntryStatus.POSTED, JournalEntryStatus.REVERSED)),
                JournalEntry.fiscal_period_id == FiscalPeriod.id,
                JournalEntry.entry_date >= FiscalPeriod.start_date,
                JournalEntry.entry_date <= FiscalPeriod.end_date,
            )
            .correlate(FiscalPeriod)
            .subquery("close_expected_journal_lines")
        )
        actual_postings = (
            select(
                LedgerPosting.journal_entry_line_id.label("line_id"),
                LedgerPosting.account_id,
                LedgerPosting.debit,
                LedgerPosting.credit,
                LedgerPosting.fiscal_period_id,
            )
            .where(
                LedgerPosting.organization_id == organization_id,
                LedgerPosting.fiscal_period_id == FiscalPeriod.id,
                LedgerPosting.posting_date >= FiscalPeriod.start_date,
                LedgerPosting.posting_date <= FiscalPeriod.end_date,
            )
            .correlate(FiscalPeriod)
            .subquery("close_actual_ledger_postings")
        )

        expected_count = (
            select(func.count())
            .select_from(expected_lines)
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        actual_count = (
            select(func.count())
            .select_from(actual_postings)
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        missing_postings = (
            select(aggregate_ids(expected_lines.c.line_id))
            .select_from(
                expected_lines.outerjoin(
                    actual_postings,
                    actual_postings.c.line_id == expected_lines.c.line_id,
                )
            )
            .where(actual_postings.c.line_id.is_(None))
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        orphan_postings = (
            select(aggregate_ids(actual_postings.c.line_id))
            .select_from(
                actual_postings.outerjoin(
                    expected_lines,
                    expected_lines.c.line_id == actual_postings.c.line_id,
                )
            )
            .where(expected_lines.c.line_id.is_(None))
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        mismatched_postings = (
            select(aggregate_ids(expected_lines.c.line_id))
            .select_from(
                expected_lines.join(
                    actual_postings,
                    actual_postings.c.line_id == expected_lines.c.line_id,
                )
            )
            .where(
                or_(
                    expected_lines.c.account_id != actual_postings.c.account_id,
                    func.coalesce(expected_lines.c.debit, 0)
                    != func.coalesce(actual_postings.c.debit, 0),
                    func.coalesce(expected_lines.c.credit, 0)
                    != func.coalesce(actual_postings.c.credit, 0),
                    expected_lines.c.fiscal_period_id != actual_postings.c.fiscal_period_id,
                )
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )

        trial_balance_filters = (
            Account.organization_id == organization_id,
            LedgerPosting.organization_id == organization_id,
            LedgerPosting.fiscal_period_id == FiscalPeriod.id,
            LedgerPosting.posting_date >= FiscalPeriod.start_date,
            LedgerPosting.posting_date <= FiscalPeriod.end_date,
        )
        trial_balance_row_count = (
            select(func.count(func.distinct(LedgerPosting.account_id)))
            .select_from(LedgerPosting)
            .join(Account, Account.id == LedgerPosting.account_id)
            .where(*trial_balance_filters)
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        trial_balance_debit = (
            select(func.coalesce(func.sum(LedgerPosting.debit), 0))
            .select_from(LedgerPosting)
            .join(Account, Account.id == LedgerPosting.account_id)
            .where(*trial_balance_filters)
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        trial_balance_credit = (
            select(func.coalesce(func.sum(LedgerPosting.credit), 0))
            .select_from(LedgerPosting)
            .join(Account, Account.id == LedgerPosting.account_id)
            .where(*trial_balance_filters)
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )

        posted_journal_exists = (
            select(SupplierInvoiceJournalDraft.id)
            .join(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == SupplierInvoiceJournalDraft.organization_id,
                    JournalEntry.id == SupplierInvoiceJournalDraft.journal_entry_id,
                ),
            )
            .where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.invoice_id == SupplierInvoice.id,
                JournalEntry.status == JournalEntryStatus.POSTED,
            )
            .correlate(SupplierInvoice)
            .exists()
        )
        posted_journal_in_period_exists = (
            select(SupplierInvoiceJournalDraft.id)
            .join(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == SupplierInvoiceJournalDraft.organization_id,
                    JournalEntry.id == SupplierInvoiceJournalDraft.journal_entry_id,
                ),
            )
            .where(
                SupplierInvoiceJournalDraft.organization_id == organization_id,
                SupplierInvoiceJournalDraft.invoice_id == SupplierInvoice.id,
                JournalEntry.status == JournalEntryStatus.POSTED,
                JournalEntry.fiscal_period_id == FiscalPeriod.id,
                JournalEntry.entry_date >= FiscalPeriod.start_date,
                JournalEntry.entry_date <= FiscalPeriod.end_date,
            )
            .correlate(SupplierInvoice, FiscalPeriod)
            .exists()
        )

        customer_invoice_posted_journal_exists = (
            select(CustomerInvoiceJournalEntry.id)
            .join(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == CustomerInvoiceJournalEntry.organization_id,
                    JournalEntry.id == CustomerInvoiceJournalEntry.journal_entry_id,
                ),
            )
            .where(
                CustomerInvoiceJournalEntry.organization_id == organization_id,
                CustomerInvoiceJournalEntry.invoice_id == CustomerInvoice.id,
                JournalEntry.status == JournalEntryStatus.POSTED,
            )
            .correlate(CustomerInvoice)
            .exists()
        )
        customer_invoice_posted_journal_in_period_exists = (
            select(CustomerInvoiceJournalEntry.id)
            .join(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == CustomerInvoiceJournalEntry.organization_id,
                    JournalEntry.id == CustomerInvoiceJournalEntry.journal_entry_id,
                ),
            )
            .where(
                CustomerInvoiceJournalEntry.organization_id == organization_id,
                CustomerInvoiceJournalEntry.invoice_id == CustomerInvoice.id,
                JournalEntry.status == JournalEntryStatus.POSTED,
                JournalEntry.fiscal_period_id == FiscalPeriod.id,
                JournalEntry.entry_date >= FiscalPeriod.start_date,
                JournalEntry.entry_date <= FiscalPeriod.end_date,
            )
            .correlate(CustomerInvoice, FiscalPeriod)
            .exists()
        )

        draft_supplier_invoices = (
            select(func.count(SupplierInvoice.id))
            .where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.invoice_date >= FiscalPeriod.start_date,
                SupplierInvoice.invoice_date <= FiscalPeriod.end_date,
                SupplierInvoice.status == SupplierInvoiceStatus.DRAFT,
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        approved_supplier_invoices_without_posted_journal = (
            select(func.count(SupplierInvoice.id))
            .where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.invoice_date >= FiscalPeriod.start_date,
                SupplierInvoice.invoice_date <= FiscalPeriod.end_date,
                SupplierInvoice.status == SupplierInvoiceStatus.APPROVED,
                ~posted_journal_exists,
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        approved_supplier_invoices_posted_outside_period = (
            select(func.count(SupplierInvoice.id))
            .where(
                SupplierInvoice.organization_id == organization_id,
                SupplierInvoice.invoice_date >= FiscalPeriod.start_date,
                SupplierInvoice.invoice_date <= FiscalPeriod.end_date,
                SupplierInvoice.status == SupplierInvoiceStatus.APPROVED,
                posted_journal_exists,
                ~posted_journal_in_period_exists,
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )

        draft_customer_invoices = (
            select(func.count(CustomerInvoice.id))
            .where(
                CustomerInvoice.organization_id == organization_id,
                CustomerInvoice.invoice_date >= FiscalPeriod.start_date,
                CustomerInvoice.invoice_date <= FiscalPeriod.end_date,
                CustomerInvoice.status == CustomerInvoiceStatus.DRAFT,
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )

        issued_customer_invoices_without_posted_journal = (
            select(func.count(CustomerInvoice.id))
            .where(
                CustomerInvoice.organization_id == organization_id,
                CustomerInvoice.invoice_date >= FiscalPeriod.start_date,
                CustomerInvoice.invoice_date <= FiscalPeriod.end_date,
                CustomerInvoice.status == CustomerInvoiceStatus.ISSUED,
                ~customer_invoice_posted_journal_exists,
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        issued_customer_invoices_posted_outside_period = (
            select(func.count(CustomerInvoice.id))
            .where(
                CustomerInvoice.organization_id == organization_id,
                CustomerInvoice.invoice_date >= FiscalPeriod.start_date,
                CustomerInvoice.invoice_date <= FiscalPeriod.end_date,
                CustomerInvoice.status == CustomerInvoiceStatus.ISSUED,
                customer_invoice_posted_journal_exists,
                ~customer_invoice_posted_journal_in_period_exists,
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )

        # Match CustomerReceiptRepository.sum_allocated_for_receipt semantics:
        # fully reversed allocations do not consume the receipt's available amount.
        reversed_allocation_exists = (
            select(CustomerReceiptAllocationReversal.id)
            .where(
                CustomerReceiptAllocationReversal.organization_id
                == CustomerReceiptAllocation.organization_id,
                CustomerReceiptAllocationReversal.allocation_id
                == CustomerReceiptAllocation.id,
            )
            .exists()
        )
        active_receipt_allocated_amount = (
            select(func.coalesce(func.sum(CustomerReceiptAllocation.amount), 0))
            .where(
                CustomerReceiptAllocation.organization_id == organization_id,
                CustomerReceiptAllocation.receipt_id == CustomerReceipt.id,
                ~reversed_allocation_exists,
            )
            .correlate(CustomerReceipt)
            .scalar_subquery()
        )
        customer_receipts_with_unapplied_balance = (
            select(func.count(CustomerReceipt.id))
            .where(
                CustomerReceipt.organization_id == organization_id,
                CustomerReceipt.receipt_date >= FiscalPeriod.start_date,
                CustomerReceipt.receipt_date <= FiscalPeriod.end_date,
                CustomerReceipt.amount > active_receipt_allocated_amount,
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )

        def latest_confirmed_event_exists(event_model):
            event_alias = aliased(event_model)
            latest_alias = aliased(event_model)
            latest_sequence = (
                select(func.max(latest_alias.event_sequence))
                .where(
                    latest_alias.organization_id == organization_id,
                    latest_alias.bank_transaction_id == BankTransaction.id,
                )
                .correlate(BankTransaction)
                .scalar_subquery()
            )
            return (
                select(event_alias.id)
                .where(
                    event_alias.organization_id == organization_id,
                    event_alias.bank_transaction_id == BankTransaction.id,
                    event_alias.event_sequence == latest_sequence,
                    event_alias.event_type == "CONFIRMED",
                )
                .correlate(BankTransaction)
                .exists()
            )

        def latest_confirmed_event_without_posted_link_exists(event_model, link_model):
            event_alias = aliased(event_model)
            latest_alias = aliased(event_model)
            latest_sequence = (
                select(func.max(latest_alias.event_sequence))
                .where(
                    latest_alias.organization_id == organization_id,
                    latest_alias.bank_transaction_id == BankTransaction.id,
                )
                .correlate(BankTransaction)
                .scalar_subquery()
            )
            posted_link_exists = (
                select(link_model.id)
                .join(
                    JournalEntry,
                    and_(
                        JournalEntry.organization_id == link_model.organization_id,
                        JournalEntry.id == link_model.journal_entry_id,
                    ),
                )
                .where(
                    link_model.organization_id == organization_id,
                    link_model.reconciliation_event_id == event_alias.id,
                    JournalEntry.status == JournalEntryStatus.POSTED,
                )
                .correlate(event_alias)
                .exists()
            )
            return (
                select(event_alias.id)
                .where(
                    event_alias.organization_id == organization_id,
                    event_alias.bank_transaction_id == BankTransaction.id,
                    event_alias.event_sequence == latest_sequence,
                    event_alias.event_type == "CONFIRMED",
                    ~posted_link_exists,
                )
                .correlate(BankTransaction)
                .exists()
            )

        receipt_match_confirmed = latest_confirmed_event_exists(BankReconciliationEvent)
        supplier_payment_match_confirmed = latest_confirmed_event_exists(
            SupplierPaymentBankReconciliationEvent
        )
        receipt_match_without_posted_link = latest_confirmed_event_without_posted_link_exists(
            BankReconciliationEvent,
            BankReconciliationLedgerLink,
        )
        supplier_payment_match_without_posted_link = (
            latest_confirmed_event_without_posted_link_exists(
                SupplierPaymentBankReconciliationEvent,
                SupplierPaymentBankReconciliationLedgerLink,
            )
        )
        bank_transaction_filters = (
            BankTransaction.organization_id == organization_id,
            BankTransaction.transaction_date >= FiscalPeriod.start_date,
            BankTransaction.transaction_date <= FiscalPeriod.end_date,
        )
        bank_transactions_without_active_confirmed_match = (
            select(func.count(BankTransaction.id))
            .where(
                *bank_transaction_filters,
                ~or_(receipt_match_confirmed, supplier_payment_match_confirmed),
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )
        confirmed_bank_matches_without_posted_ledger_link = (
            select(func.count(BankTransaction.id))
            .where(
                *bank_transaction_filters,
                or_(
                    receipt_match_without_posted_link,
                    supplier_payment_match_without_posted_link,
                ),
            )
            .correlate(FiscalPeriod)
            .scalar_subquery()
        )

        statement = (
            select(
                FiscalPeriod.id.label("period_id"),
                FiscalPeriod.organization_id.label("organization_id"),
                FiscalPeriod.status.label("status"),
                FiscalPeriod.start_date.label("start_date"),
                FiscalPeriod.end_date.label("end_date"),
                draft_count.label("draft_journal_entries"),
                pending_journal_reversal_requests.label("pending_journal_reversal_requests"),
                expected_count.label("expected_journal_lines"),
                actual_count.label("actual_ledger_postings"),
                missing_postings.label("missing_postings"),
                orphan_postings.label("orphan_postings"),
                mismatched_postings.label("mismatched_postings"),
                trial_balance_row_count.label("trial_balance_row_count"),
                trial_balance_debit.label("trial_balance_total_debit"),
                trial_balance_credit.label("trial_balance_total_credit"),
                draft_customer_invoices.label("draft_customer_invoices"),
                issued_customer_invoices_without_posted_journal.label("issued_customer_invoices_without_posted_journal"),
                issued_customer_invoices_posted_outside_period.label("issued_customer_invoices_posted_outside_period"),
                customer_receipts_with_unapplied_balance.label(
                    "customer_receipts_with_unapplied_balance"
                ),
                draft_supplier_invoices.label("draft_supplier_invoices"),
                approved_supplier_invoices_without_posted_journal.label(
                    "approved_supplier_invoices_without_posted_journal"
                ),
                approved_supplier_invoices_posted_outside_period.label(
                    "approved_supplier_invoices_posted_outside_period"
                ),
                bank_transactions_without_active_confirmed_match.label(
                    "bank_transactions_without_active_confirmed_match"
                ),
                confirmed_bank_matches_without_posted_ledger_link.label(
                    "confirmed_bank_matches_without_posted_ledger_link"
                ),
            )
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == period_id,
            )
        )
        row = (await self.session.execute(statement)).mappings().one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")
        if row["status"] != FiscalPeriodStatus.OPEN:
            raise HTTPException(
                status_code=409,
                detail="Only an open fiscal period can be evaluated for closing",
            )

        missing_ids = sorted(decode_ids(row["missing_postings"]))
        orphan_ids = sorted(decode_ids(row["orphan_postings"]))
        mismatched_ids = sorted(decode_ids(row["mismatched_postings"]))
        ledger_reconciled = not missing_ids and not orphan_ids and not mismatched_ids
        reconciliation = {
            "organization_id": organization_id,
            "fiscal_period_id": period_id,
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "expected_journal_lines": int(row["expected_journal_lines"] or 0),
            "actual_ledger_postings": int(row["actual_ledger_postings"] or 0),
            "missing_postings": missing_ids,
            "orphan_postings": orphan_ids,
            "mismatched_postings": mismatched_ids,
            "is_reconciled": ledger_reconciled,
        }
        reconciliation_exception_count = (
            len(missing_ids) + len(orphan_ids) + len(mismatched_ids)
        )
        if not ledger_reconciled and reconciliation_exception_count == 0:
            reconciliation_exception_count = 1

        total_debit = Decimal(str(row["trial_balance_total_debit"] or 0))
        total_credit = Decimal(str(row["trial_balance_total_credit"] or 0))
        balance_difference = total_debit - total_credit
        ledger_balanced = balance_difference == Decimal("0.00")
        balance_control = {
            "row_count": int(row["trial_balance_row_count"] or 0),
            "total_debit": total_debit,
            "total_credit": total_credit,
            "balance_difference": balance_difference,
            "is_balanced": ledger_balanced,
        }
        draft_journal_entries = int(row["draft_journal_entries"] or 0)
        pending_reversal_count = int(row["pending_journal_reversal_requests"] or 0)
        ledger_gate_passed = (
            draft_journal_entries == 0
            and pending_reversal_count == 0
            and ledger_reconciled
            and ledger_balanced
        )

        checks = [
            {
                "code": "UNPOSTED_JOURNAL_ENTRIES",
                "scope": "GENERAL_LEDGER",
                "severity": "BLOCKER",
                "count": draft_journal_entries,
                "passed": draft_journal_entries == 0,
                "blocks_close": True,
                "message": "No draft journal entries may remain in the selected period.",
                "details": {},
            },
            {
                "code": "PENDING_JOURNAL_REVERSAL_REQUESTS",
                "scope": "GENERAL_LEDGER",
                "severity": "BLOCKER",
                "count": pending_reversal_count,
                "passed": pending_reversal_count == 0,
                "blocks_close": True,
                "message": "All posted-journal reversal requests must be approved or rejected before the period can close.",
                "details": {},
            },
            {
                "code": "LEDGER_POSTING_RECONCILIATION",
                "scope": "GENERAL_LEDGER",
                "severity": "BLOCKER",
                "count": reconciliation_exception_count,
                "passed": ledger_reconciled,
                "blocks_close": True,
                "message": "Every line from a POSTED or REVERSED journal must have exactly one matching retained ledger posting.",
                "details": reconciliation,
            },
            {
                "code": "TRIAL_BALANCE",
                "scope": "GENERAL_LEDGER",
                "severity": "BLOCKER",
                "count": 0 if ledger_balanced else 1,
                "passed": ledger_balanced,
                "blocks_close": True,
                "message": "The selected period trial balance must be balanced.",
                "details": balance_control,
            },
            {
                "code": "DRAFT_CUSTOMER_INVOICES",
                "scope": "ACCOUNTS_RECEIVABLE",
                "severity": "REVIEW",
                "count": int(row["draft_customer_invoices"] or 0),
                "passed": int(row["draft_customer_invoices"] or 0) == 0,
                "blocks_close": False,
                "message": (
                    "Customer invoices dated in this period are still in DRAFT "
                    "and have not been issued."
                ),
                "details": {},
            },
            {
                "code": "ISSUED_CUSTOMER_INVOICES_WITHOUT_POSTED_JOURNAL",
                "scope": "ACCOUNTS_RECEIVABLE",
                "severity": "REVIEW",
                "count": int(row["issued_customer_invoices_without_posted_journal"] or 0),
                "passed": int(row["issued_customer_invoices_without_posted_journal"] or 0) == 0,
                "blocks_close": False,
                "message": "Issued customer invoices dated in this period have no source-linked journal currently in POSTED status.",
                "details": {},
            },
            {
                "code": "ISSUED_CUSTOMER_INVOICES_POSTED_OUTSIDE_PERIOD",
                "scope": "ACCOUNTS_RECEIVABLE",
                "severity": "REVIEW",
                "count": int(row["issued_customer_invoices_posted_outside_period"] or 0),
                "passed": int(row["issued_customer_invoices_posted_outside_period"] or 0) == 0,
                "blocks_close": False,
                "message": "Issued customer invoices dated in this period are linked only to POSTED journals in another period or outside the period dates.",
                "details": {},
            },
            {
                "code": "CUSTOMER_RECEIPTS_WITH_UNAPPLIED_BALANCE",
                "scope": "ACCOUNTS_RECEIVABLE",
                "severity": "REVIEW",
                "count": int(row["customer_receipts_with_unapplied_balance"] or 0),
                "passed": int(row["customer_receipts_with_unapplied_balance"] or 0) == 0,
                "blocks_close": False,
                "message": (
                    "Customer receipts dated in this period retain an unapplied balance "
                    "after excluding reversed allocations."
                ),
                "details": {
                    "allocation_semantics": (
                        "Active allocations are summed per receipt; allocations with an "
                        "append-only reversal are excluded. Counts are receipts, not "
                        "cross-currency amounts."
                    )
                },
            },
            {
                "code": "DRAFT_SUPPLIER_INVOICES",
                "scope": "ACCOUNTS_PAYABLE",
                "severity": "REVIEW",
                "count": int(row["draft_supplier_invoices"] or 0),
                "passed": int(row["draft_supplier_invoices"] or 0) == 0,
                "blocks_close": False,
                "message": "Supplier invoices dated in this period are still awaiting approval.",
                "details": {},
            },
            {
                "code": "APPROVED_SUPPLIER_INVOICES_WITHOUT_POSTED_JOURNAL",
                "scope": "ACCOUNTS_PAYABLE",
                "severity": "REVIEW",
                "count": int(row["approved_supplier_invoices_without_posted_journal"] or 0),
                "passed": int(row["approved_supplier_invoices_without_posted_journal"] or 0) == 0,
                "blocks_close": False,
                "message": "Approved supplier invoices dated in this period have no source-linked POSTED journal.",
                "details": {},
            },
            {
                "code": "APPROVED_SUPPLIER_INVOICES_POSTED_OUTSIDE_PERIOD",
                "scope": "ACCOUNTS_PAYABLE",
                "severity": "REVIEW",
                "count": int(row["approved_supplier_invoices_posted_outside_period"] or 0),
                "passed": int(row["approved_supplier_invoices_posted_outside_period"] or 0) == 0,
                "blocks_close": False,
                "message": "Approved supplier invoices dated in this period are linked only to POSTED journals in another period or outside the period dates.",
                "details": {},
            },
            {
                "code": "BANK_TRANSACTIONS_WITHOUT_ACTIVE_CONFIRMED_MATCH",
                "scope": "TREASURY",
                "severity": "REVIEW",
                "count": int(row["bank_transactions_without_active_confirmed_match"] or 0),
                "passed": int(row["bank_transactions_without_active_confirmed_match"] or 0) == 0,
                "blocks_close": False,
                "message": "Imported bank movements dated in this period have no latest confirmed customer-receipt or supplier-payment reconciliation.",
                "details": {
                    "event_semantics": "A movement is treated as matched only when the latest event in either supported reconciliation stream is CONFIRMED."
                },
            },
            {
                "code": "CONFIRMED_BANK_MATCHES_WITHOUT_POSTED_LEDGER_LINK",
                "scope": "TREASURY",
                "severity": "REVIEW",
                "count": int(row["confirmed_bank_matches_without_posted_ledger_link"] or 0),
                "passed": int(row["confirmed_bank_matches_without_posted_ledger_link"] or 0) == 0,
                "blocks_close": False,
                "message": "Confirmed bank reconciliations dated in this period have no linked journal entry currently in POSTED status.",
                "details": {
                    "link_semantics": "A missing link or a link whose journal is DRAFT or REVERSED remains a review exception."
                },
            },
        ]

        return {
            "period_id": row["period_id"],
            "organization_id": organization_id,
            "status": row["status"],
            "start_date": row["start_date"],
            "end_date": row["end_date"],
            "ledger_gate_passed": ledger_gate_passed,
            "review_required": any(
                check["severity"] == "REVIEW" and not check["passed"] for check in checks
            ),
            "checks": checks,
        }

    async def _require_close_readiness(
        self, organization_id: str, period_id: str
    ) -> dict[str, object]:
        readiness = await self.close_readiness(organization_id, period_id)
        if readiness["ready_to_close"]:
            return readiness
        if readiness["pending_journal_reversal_requests"]:
            raise HTTPException(
                status_code=409,
                detail="Fiscal period contains pending journal reversal requests",
            )
        if readiness["draft_journal_entries"]:
            raise HTTPException(
                status_code=409,
                detail="Fiscal period contains unposted journal entries",
            )
        if not readiness["ledger_reconciled"]:
            reconciliation = readiness["reconciliation"]
            raise HTTPException(
                status_code=409,
                detail=(
                    "Fiscal period ledger is not reconciled: "
                    f"missing={reconciliation['missing_postings']}, "
                    f"orphan={reconciliation['orphan_postings']}, "
                    f"mismatched={reconciliation['mismatched_postings']}"
                ),
            )
        raise HTTPException(status_code=409, detail="Fiscal period ledger is not balanced")

    async def close_period(self, organization_id: str, period_id: str, actor_id: str) -> FiscalPeriod:
        period = await self.session.scalar(
            select(FiscalPeriod)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == period_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")
        if period.status == FiscalPeriodStatus.CLOSED:
            latest_closed_run_id = await self.session.scalar(
                select(FiscalPeriodCloseRun.id)
                .where(
                    FiscalPeriodCloseRun.organization_id == organization_id,
                    FiscalPeriodCloseRun.fiscal_period_id == period_id,
                )
                .order_by(FiscalPeriodCloseRun.sequence_number.desc())
                .limit(1)
            )
            if latest_closed_run_id is not None:
                latest_event_type = await self.session.scalar(
                    select(FiscalPeriodCloseRunEvent.event_type)
                    .where(
                        FiscalPeriodCloseRunEvent.organization_id == organization_id,
                        FiscalPeriodCloseRunEvent.close_run_id == latest_closed_run_id,
                    )
                    .order_by(FiscalPeriodCloseRunEvent.sequence_number.desc())
                    .limit(1)
                )
                if latest_event_type == "CLOSED":
                    # A retry after a committed close is a read-only success.
                    return period
            raise HTTPException(status_code=409, detail="Only an open fiscal period can be closed")
        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(status_code=409, detail="Only an open fiscal period can be closed")

        latest_run = await self.session.scalar(
            select(FiscalPeriodCloseRun)
            .where(
                FiscalPeriodCloseRun.organization_id == organization_id,
                FiscalPeriodCloseRun.fiscal_period_id == period_id,
            )
            .order_by(FiscalPeriodCloseRun.sequence_number.desc())
            .limit(1)
            .with_for_update()
        )
        if latest_run is None:
            # Keep the close endpoint actionable when the period already has
            # hard blockers, while never allowing readiness to replace sign-off.
            await self._require_close_readiness(organization_id, period_id)
            raise HTTPException(
                status_code=409,
                detail="A current, independently approved close run is required before closing the fiscal period",
            )

        approval_event = await self.session.scalar(
            select(FiscalPeriodCloseRunEvent)
            .where(
                FiscalPeriodCloseRunEvent.organization_id == organization_id,
                FiscalPeriodCloseRunEvent.close_run_id == latest_run.id,
            )
            .order_by(FiscalPeriodCloseRunEvent.sequence_number.desc())
            .limit(1)
            .with_for_update()
        )
        if approval_event is None or approval_event.event_type != "APPROVED":
            await self._require_close_readiness(organization_id, period_id)
            raise HTTPException(
                status_code=409,
                detail="The latest close run must have an independent APPROVED decision before closing",
            )

        if (
            latest_run.source_revision is None
            or latest_run.source_revision != period.source_revision
        ):
            stale_reason = "Financial source data changed after the approved snapshot was captured"
            self.session.add(
                FiscalPeriodCloseRunEvent(
                    organization_id=organization_id,
                    close_run_id=latest_run.id,
                    sequence_number=3,
                    request_id=approval_event.request_id,
                    event_type="STALE",
                    reason=stale_reason,
                    actor_id=actor_id,
                    acknowledge_review_items=approval_event.acknowledge_review_items,
                )
            )
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="FISCAL_PERIOD_CLOSE_RUN_STALE",
                    request_id=approval_event.request_id,
                ),
                entity_type="fiscal_period_close_run",
                entity_id=latest_run.id,
                payload={
                    "fiscal_period_id": period_id,
                    "snapshot_sha256": latest_run.snapshot_sha256,
                    "captured_source_revision": latest_run.source_revision,
                    "current_source_revision": period.source_revision,
                    "event": "STALE",
                    "stale_reason": "SOURCE_REVISION_CHANGED_BEFORE_FINAL_CLOSE",
                },
            )
            await self.session.commit()
            raise HTTPException(
                status_code=409,
                detail="Financial source data changed after approval; capture and approve a new close run",
            )

        # Import locally to avoid a module cycle: the close-run service delegates
        # checklist capture to this service.
        from app.services.accounting.fiscal_period_close_run_service import (
            FiscalPeriodCloseRunService,
        )

        close_run_service = FiscalPeriodCloseRunService(self.session)
        if latest_run.checklist_version != close_run_service.CHECKLIST_VERSION:
            raise HTTPException(
                status_code=409,
                detail="The approved close run uses an outdated checklist version; create and approve a new run",
            )
        try:
            stored_snapshot = json.loads(latest_run.snapshot_json)
            _, stored_digest = close_run_service._canonical_snapshot(stored_snapshot)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=409,
                detail="The approved close-run snapshot cannot be verified",
            )
        if stored_digest != latest_run.snapshot_sha256:
            raise HTTPException(
                status_code=409,
                detail="The approved close-run snapshot integrity check failed",
            )

        current_checklist, _, current_digest = await close_run_service._capture(
            organization_id, period_id
        )
        if current_digest != latest_run.snapshot_sha256:
            stale_reason = "The approved close-run snapshot changed before final closure"
            self.session.add(
                FiscalPeriodCloseRunEvent(
                    organization_id=organization_id,
                    close_run_id=latest_run.id,
                    sequence_number=3,
                    request_id=approval_event.request_id,
                    event_type="STALE",
                    reason=stale_reason,
                    actor_id=actor_id,
                    acknowledge_review_items=approval_event.acknowledge_review_items,
                )
            )
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="FISCAL_PERIOD_CLOSE_RUN_STALE",
                    request_id=approval_event.request_id,
                ),
                entity_type="fiscal_period_close_run",
                entity_id=latest_run.id,
                payload={
                    "fiscal_period_id": period_id,
                    "snapshot_sha256": latest_run.snapshot_sha256,
                    "current_snapshot_sha256": current_digest,
                    "event": "STALE",
                    "stale_reason": "CHECKLIST_CHANGED_BEFORE_FINAL_CLOSE",
                },
            )
            await self.session.commit()
            raise HTTPException(
                status_code=409,
                detail="The approved close-run snapshot is stale; capture and approve a new close run",
            )
        if not current_checklist.ledger_gate_passed:
            raise HTTPException(
                status_code=409,
                detail="The approved close-run snapshot does not pass the general-ledger hard gate",
            )
        if current_checklist.review_required and not approval_event.acknowledge_review_items:
            raise HTTPException(
                status_code=409,
                detail="The approved close run does not acknowledge the current review exceptions",
            )

        readiness = await self._require_close_readiness(organization_id, period_id)

        close_event = FiscalPeriodCloseRunEvent(
            organization_id=organization_id,
            close_run_id=latest_run.id,
            sequence_number=3,
            request_id=approval_event.request_id,
            event_type="CLOSED",
            reason="Fiscal period closed using the current approved close-run snapshot",
            actor_id=actor_id,
            acknowledge_review_items=approval_event.acknowledge_review_items,
        )
        self.session.add(close_event)
        # The database event trigger requires the period to remain OPEN while
        # the immutable CLOSED event is appended. A second trigger then requires
        # that event before the status transition is accepted.
        await self.session.flush()

        period.status = FiscalPeriodStatus.CLOSED
        await self.session.flush()
        await self.audit_repository.append(
            AuditContext(
                organization_id=organization_id,
                actor_id=actor_id,
                action="FISCAL_PERIOD_CLOSE_RUN_CLOSED",
                request_id=approval_event.request_id,
            ),
            entity_type="fiscal_period_close_run",
            entity_id=latest_run.id,
            payload={
                "fiscal_period_id": period.id,
                "snapshot_sha256": latest_run.snapshot_sha256,
                "source_revision": latest_run.source_revision,
                "approved_by_user_id": approval_event.actor_id,
                "closed_by_user_id": actor_id,
                "event": "CLOSED",
            },
        )
        await self.audit_repository.append(
            AuditContext(
                organization_id=organization_id,
                actor_id=actor_id,
                action="FISCAL_PERIOD_CLOSED",
                request_id=approval_event.request_id,
            ),
            entity_type="fiscal_period",
            entity_id=period.id,
            payload={
                "fiscal_period_id": period.id,
                "fiscal_year_id": period.fiscal_year_id,
                "start_date": period.start_date.isoformat(),
                "end_date": period.end_date.isoformat(),
                "resulting_status": period.status.value,
                "close_run_id": latest_run.id,
                "close_run_sha256": latest_run.snapshot_sha256,
                "approved_by_user_id": approval_event.actor_id,
                "close_readiness": readiness,
            },
        )
        await self.session.commit()
        await self.session.refresh(period)
        return period

    async def reopen_period(
        self,
        organization_id: str,
        period_id: str,
        actor_id: str,
        data: FiscalPeriodReopen,
    ) -> FiscalPeriod:
        reason = data.reason.strip()
        if not reason:
            raise HTTPException(status_code=422, detail="Reopen reason must not be blank")

        period = await self.session.scalar(
            select(FiscalPeriod)
            .where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == period_id,
            )
            .with_for_update()
        )
        if period is None:
            raise HTTPException(status_code=404, detail="Fiscal period not found")
        if period.status != FiscalPeriodStatus.CLOSED:
            raise HTTPException(status_code=409, detail="Only a closed fiscal period can be reopened")

        # Append the evidence before changing status: PostgreSQL requires a
        # fresh reopen audit event from the current CLOSED cycle.
        await self.audit_repository.append(
            AuditContext(
                organization_id=organization_id,
                actor_id=actor_id,
                action="FISCAL_PERIOD_REOPENED",
            ),
            entity_type="fiscal_period",
            entity_id=period.id,
            payload={
                "fiscal_period_id": period.id,
                "fiscal_year_id": period.fiscal_year_id,
                "start_date": period.start_date.isoformat(),
                "end_date": period.end_date.isoformat(),
                "previous_status": FiscalPeriodStatus.CLOSED.value,
                "resulting_status": FiscalPeriodStatus.OPEN.value,
                "reason": reason,
            },
        )
        period.status = FiscalPeriodStatus.OPEN
        await self.session.flush()
        await self.session.commit()
        await self.session.refresh(period)
        return period
