from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.audit.audit_context import AuditContext
from app.core.enums.accounting import FiscalPeriodStatus, FiscalYearStatus
from app.domain.accounting.fiscal_year.rules import FiscalPeriodRules
from app.domain.accounting.ledger.trial_balance_control import trial_balance_control
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.fiscal_year import FiscalYear
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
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
        ready_to_close = draft_count == 0 and ledger_reconciled and ledger_balanced

        return {
            "period_id": period.id,
            "organization_id": organization_id,
            "status": period.status,
            "draft_journal_entries": draft_count,
            "ledger_reconciled": ledger_reconciled,
            "ledger_balanced": ledger_balanced,
            "ready_to_close": ready_to_close,
            "reconciliation": reconciliation,
            "balance_control": balance_control,
        }

    async def close_checklist(self, organization_id: str, period_id: str) -> dict[str, object]:
        """Return ledger blockers plus AP and Treasury review exceptions without mutating state."""
        readiness = await self.close_readiness(organization_id, period_id)
        period = await self.get_by_id(organization_id, period_id)

        draft_supplier_invoices = int(
            await self.session.scalar(
                select(func.count(SupplierInvoice.id)).where(
                    SupplierInvoice.organization_id == organization_id,
                    SupplierInvoice.invoice_date >= period.start_date,
                    SupplierInvoice.invoice_date <= period.end_date,
                    SupplierInvoice.status == SupplierInvoiceStatus.DRAFT,
                )
            )
            or 0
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
                JournalEntry.fiscal_period_id == period.id,
                JournalEntry.entry_date >= period.start_date,
                JournalEntry.entry_date <= period.end_date,
            )
            .exists()
        )

        approved_supplier_invoices_without_posted_journal = int(
            await self.session.scalar(
                select(func.count(SupplierInvoice.id)).where(
                    SupplierInvoice.organization_id == organization_id,
                    SupplierInvoice.invoice_date >= period.start_date,
                    SupplierInvoice.invoice_date <= period.end_date,
                    SupplierInvoice.status == SupplierInvoiceStatus.APPROVED,
                    ~posted_journal_exists,
                )
            )
            or 0
        )
        approved_supplier_invoices_posted_outside_period = int(
            await self.session.scalar(
                select(func.count(SupplierInvoice.id)).where(
                    SupplierInvoice.organization_id == organization_id,
                    SupplierInvoice.invoice_date >= period.start_date,
                    SupplierInvoice.invoice_date <= period.end_date,
                    SupplierInvoice.status == SupplierInvoiceStatus.APPROVED,
                    posted_journal_exists,
                    ~posted_journal_in_period_exists,
                )
            )
            or 0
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
        bank_transaction_period_filters = (
            BankTransaction.organization_id == organization_id,
            BankTransaction.transaction_date >= period.start_date,
            BankTransaction.transaction_date <= period.end_date,
        )
        bank_transactions_without_active_confirmed_match = int(
            await self.session.scalar(
                select(func.count(BankTransaction.id)).where(
                    *bank_transaction_period_filters,
                    ~or_(receipt_match_confirmed, supplier_payment_match_confirmed),
                )
            )
            or 0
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
        confirmed_bank_matches_without_posted_ledger_link = int(
            await self.session.scalar(
                select(func.count(BankTransaction.id)).where(
                    *bank_transaction_period_filters,
                    or_(
                        receipt_match_without_posted_link,
                        supplier_payment_match_without_posted_link,
                    ),
                )
            )
            or 0
        )

        reconciliation = readiness["reconciliation"]
        reconciliation_exception_count = sum(
            int(reconciliation.get(key, 0) or 0)
            for key in ("missing_postings", "orphan_postings", "mismatched_postings")
        )
        if not readiness["ledger_reconciled"] and reconciliation_exception_count == 0:
            reconciliation_exception_count = 1

        checks = [
            {
                "code": "UNPOSTED_JOURNAL_ENTRIES",
                "scope": "GENERAL_LEDGER",
                "severity": "BLOCKER",
                "count": readiness["draft_journal_entries"],
                "passed": readiness["draft_journal_entries"] == 0,
                "blocks_close": True,
                "message": "No draft journal entries may remain in the selected period.",
                "details": {},
            },
            {
                "code": "LEDGER_POSTING_RECONCILIATION",
                "scope": "GENERAL_LEDGER",
                "severity": "BLOCKER",
                "count": reconciliation_exception_count,
                "passed": readiness["ledger_reconciled"],
                "blocks_close": True,
                "message": "Every posted journal line must have exactly one matching ledger posting.",
                "details": reconciliation,
            },
            {
                "code": "TRIAL_BALANCE",
                "scope": "GENERAL_LEDGER",
                "severity": "BLOCKER",
                "count": 0 if readiness["ledger_balanced"] else 1,
                "passed": readiness["ledger_balanced"],
                "blocks_close": True,
                "message": "The selected period trial balance must be balanced.",
                "details": readiness["balance_control"],
            },
            {
                "code": "DRAFT_SUPPLIER_INVOICES",
                "scope": "ACCOUNTS_PAYABLE",
                "severity": "REVIEW",
                "count": draft_supplier_invoices,
                "passed": draft_supplier_invoices == 0,
                "blocks_close": False,
                "message": "Supplier invoices dated in this period are still awaiting approval.",
                "details": {},
            },
            {
                "code": "APPROVED_SUPPLIER_INVOICES_WITHOUT_POSTED_JOURNAL",
                "scope": "ACCOUNTS_PAYABLE",
                "severity": "REVIEW",
                "count": approved_supplier_invoices_without_posted_journal,
                "passed": approved_supplier_invoices_without_posted_journal == 0,
                "blocks_close": False,
                "message": "Approved supplier invoices dated in this period have no source-linked POSTED journal.",
                "details": {},
            },
            {
                "code": "APPROVED_SUPPLIER_INVOICES_POSTED_OUTSIDE_PERIOD",
                "scope": "ACCOUNTS_PAYABLE",
                "severity": "REVIEW",
                "count": approved_supplier_invoices_posted_outside_period,
                "passed": approved_supplier_invoices_posted_outside_period == 0,
                "blocks_close": False,
                "message": "Approved supplier invoices dated in this period are linked only to POSTED journals in another period or outside the period dates.",
                "details": {},
            },
            {
                "code": "BANK_TRANSACTIONS_WITHOUT_ACTIVE_CONFIRMED_MATCH",
                "scope": "TREASURY",
                "severity": "REVIEW",
                "count": bank_transactions_without_active_confirmed_match,
                "passed": bank_transactions_without_active_confirmed_match == 0,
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
                "count": confirmed_bank_matches_without_posted_ledger_link,
                "passed": confirmed_bank_matches_without_posted_ledger_link == 0,
                "blocks_close": False,
                "message": "Confirmed bank reconciliations dated in this period have no linked journal entry currently in POSTED status.",
                "details": {
                    "link_semantics": "A missing link or a link whose journal is DRAFT or REVERSED remains a review exception."
                },
            },
        ]

        return {
            "period_id": period.id,
            "organization_id": organization_id,
            "status": period.status,
            "start_date": period.start_date,
            "end_date": period.end_date,
            "ledger_gate_passed": bool(readiness["ready_to_close"]),
            "review_required": any(
                check["severity"] == "REVIEW" and not check["passed"] for check in checks
            ),
            "checks": checks,
        }

    async def close_period(self, organization_id: str, period_id: str, actor_id: str) -> FiscalPeriod:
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
        if period.status != FiscalPeriodStatus.OPEN:
            raise HTTPException(status_code=409, detail="Only an open fiscal period can be closed")

        readiness = await self.close_readiness(organization_id, period_id)
        if not readiness["ready_to_close"]:
            if readiness["draft_journal_entries"]:
                raise HTTPException(status_code=409, detail="Fiscal period contains unposted journal entries")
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

        period.status = FiscalPeriodStatus.CLOSED
        await self.session.flush()
        await self.audit_repository.append(
            AuditContext(
                organization_id=organization_id,
                actor_id=actor_id,
                action="FISCAL_PERIOD_CLOSED",
            ),
            entity_type="fiscal_period",
            entity_id=period.id,
            payload={
                "fiscal_period_id": period.id,
                "fiscal_year_id": period.fiscal_year_id,
                "start_date": period.start_date.isoformat(),
                "end_date": period.end_date.isoformat(),
                "resulting_status": period.status.value,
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

        period.status = FiscalPeriodStatus.OPEN
        await self.session.flush()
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
                "resulting_status": period.status.value,
                "reason": reason,
            },
        )
        await self.session.commit()
        await self.session.refresh(period)
        return period
