import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, undefer

from app.services.accounting.fiscal_period_mutation_guard import lock_open_fiscal_periods_for_dates
from app.audit.audit_context import AuditContext
from app.models.accounting.account import Account
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.accounting.ledger_posting import LedgerPosting
from app.models.supplier_invoice import SupplierInvoice, SupplierInvoiceStatus
from app.models.supplier_invoice_accounting_coding import SupplierInvoiceAccountingCoding
from app.models.supplier_payment import (
    SupplierPayment,
    SupplierPaymentAllocation,
    SupplierPaymentMethod,
    SupplierPaymentReversal,
)
from app.models.supplier_payment_bank_reconciliation_event import (
    SupplierPaymentBankReconciliationEvent,
)
from app.models.supplier_payment_bank_reconciliation_ledger_link import (
    SupplierPaymentBankReconciliationLedgerLink,
)
from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_reconciliation_ledger_link import BankReconciliationLedgerLink
from app.models.treasury.bank_statement_import import BankStatementImport, BankStatementImportLine
from app.models.treasury.bank_transaction import BankTransaction
from app.repositories.audit.audit_log_repository import AuditLogRepository

CENT = Decimal("0.01")
ZERO = Decimal("0.00")


class SupplierPaymentLedgerLinkService:
    """Link a confirmed supplier debit reconciliation to an existing POSTED journal entry."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _conflict(detail: str) -> HTTPException:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    @staticmethod
    def _status_value(value: JournalEntryStatus | str) -> str:
        return value.value if isinstance(value, JournalEntryStatus) else str(value)

    @staticmethod
    def _payable_debits_match(
        expected: dict[str, Decimal],
        ledger_rows: list[LedgerPosting],
        bank_ledger_account_id: str,
    ) -> bool:
        actual: dict[str, Decimal] = {}
        for posting in ledger_rows:
            if posting.account_id == bank_ledger_account_id:
                continue
            debit = Decimal(posting.debit).quantize(CENT)
            credit = Decimal(posting.credit).quantize(CENT)
            if debit <= ZERO or credit != ZERO:
                return False
            actual[posting.account_id] = actual.get(posting.account_id, ZERO) + debit
        return actual == expected

    @staticmethod
    def _request_hash(
        organization_id: str,
        payment_id: str,
        bank_transaction_id: str,
        reconciliation_event_id: str,
        journal_entry_id: str,
    ) -> str:
        payload = {
            "organization_id": organization_id,
            "payment_id": payment_id,
            "bank_transaction_id": bank_transaction_id,
            "reconciliation_event_id": reconciliation_event_id,
            "journal_entry_id": journal_entry_id,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @classmethod
    def _serialize(
        cls,
        link: SupplierPaymentBankReconciliationLedgerLink,
        payment_id: str,
        bank_transaction_id: str,
        journal_entry_status: JournalEntryStatus | str,
    ) -> dict:
        return {
            "id": link.id,
            "organization_id": link.organization_id,
            "supplier_payment_id": payment_id,
            "bank_transaction_id": bank_transaction_id,
            "reconciliation_event_id": link.reconciliation_event_id,
            "journal_entry_id": link.journal_entry_id,
            "journal_entry_status": cls._status_value(journal_entry_status),
            "link_sequence": link.link_sequence,
            "previous_link_id": link.previous_link_id,
            "actor_id": link.actor_id,
            "idempotency_key": link.idempotency_key,
            "linked_at": link.linked_at,
            "evidence": json.loads(link.evidence_json),
        }

    async def link_posted_entry(
        self,
        organization_id: str,
        actor_id: str,
        payment_id: str,
        bank_transaction_id: str,
        confirmation_event_id: str,
        journal_entry_id: str,
        idempotency_key: str,
    ) -> dict:
        key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
        if not key or len(key) > 255:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Idempotency key must contain between 1 and 255 non-whitespace characters",
            )

        # Exact retries are read-only and must not take locks that conflict with close.
        transaction = await self.session.scalar(
            select(BankTransaction).where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.id == bank_transaction_id,
            )
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")

        confirmation = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent).where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
                SupplierPaymentBankReconciliationEvent.id == confirmation_event_id,
            )
        )
        if confirmation is None or confirmation.supplier_payment_id != payment_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Supplier reconciliation confirmation not found",
            )

        request_hash = self._request_hash(
            organization_id,
            payment_id,
            bank_transaction_id,
            confirmation_event_id,
            journal_entry_id,
        )

        async def existing_link_response() -> dict | None:
            existing = await self.session.scalar(
                select(SupplierPaymentBankReconciliationLedgerLink).where(
                    SupplierPaymentBankReconciliationLedgerLink.organization_id == organization_id,
                    SupplierPaymentBankReconciliationLedgerLink.reconciliation_event_id == confirmation_event_id,
                    SupplierPaymentBankReconciliationLedgerLink.actor_id == actor_id,
                    SupplierPaymentBankReconciliationLedgerLink.idempotency_key == key,
                )
            )
            if existing is None:
                return None
            if existing.request_hash != request_hash or existing.journal_entry_id != journal_entry_id:
                raise self._conflict("Idempotency key was already used for a different supplier ledger link")
            existing_status = await self.session.scalar(
                select(JournalEntry.status).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == existing.journal_entry_id,
                )
            )
            if existing_status is None:
                raise self._conflict("Linked journal entry is no longer available")
            return self._serialize(existing, payment_id, bank_transaction_id, existing_status)

        existing_response = await existing_link_response()
        if existing_response is not None:
            return existing_response

        await lock_open_fiscal_periods_for_dates(
            self.session,
            organization_id,
            [transaction.transaction_date],
        )

        # Period first, then the shared bank-movement serialization root.
        transaction = await self.session.scalar(
            select(BankTransaction)
            .where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.id == bank_transaction_id,
            )
            .with_for_update()
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")

        confirmation = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent)
            .where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
                SupplierPaymentBankReconciliationEvent.id == confirmation_event_id,
            )
            .with_for_update()
        )
        if confirmation is None or confirmation.supplier_payment_id != payment_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Supplier reconciliation confirmation not found",
            )

        existing_response = await existing_link_response()
        if existing_response is not None:
            return existing_response

        latest_event = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent)
            .where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
            )
            .order_by(desc(SupplierPaymentBankReconciliationEvent.event_sequence))
            .limit(1)
        )
        if (
            confirmation.event_type != "CONFIRMED"
            or latest_event is None
            or latest_event.id != confirmation.id
            or latest_event.event_type != "CONFIRMED"
        ):
            raise self._conflict("Only the latest active confirmed supplier reconciliation can be linked")

        if confirmation.actor_id == actor_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="The reconciliation confirmer cannot create its ledger link",
            )

        payment = await self.session.scalar(
            select(SupplierPayment)
            .where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.id == payment_id,
            )
            .with_for_update()
        )
        if payment is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier payment not found")
        if payment.payment_method != SupplierPaymentMethod.BANK_TRANSFER.value:
            raise self._conflict("Only bank-transfer supplier payments can be linked to a bank debit")
        if await self.session.scalar(
            select(SupplierPaymentReversal.id).where(
                SupplierPaymentReversal.organization_id == organization_id,
                SupplierPaymentReversal.payment_id == payment_id,
            )
        ):
            raise self._conflict("A reversed supplier payment cannot be linked to the general ledger")

        bank_account = await self.session.scalar(
            select(TreasuryBankAccount).where(
                TreasuryBankAccount.organization_id == organization_id,
                TreasuryBankAccount.id == transaction.treasury_bank_account_id,
            )
        )
        if bank_account is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Treasury bank account not found")

        import_record = await self.session.scalar(
            select(BankStatementImport)
            .options(undefer(BankStatementImport.source_content))
            .where(
                BankStatementImport.organization_id == organization_id,
                BankStatementImport.id == transaction.source_import_id,
                BankStatementImport.treasury_bank_account_id == transaction.treasury_bank_account_id,
            )
        )
        if import_record is None or import_record.source_content is None:
            raise self._conflict("The original bank statement evidence is unavailable")
        source_content = bytes(import_record.source_content)
        source_hash = hashlib.sha256(source_content).hexdigest()
        if (
            import_record.source_size_bytes != len(source_content)
            or source_hash != import_record.content_hash
        ):
            raise self._conflict("The retained bank statement evidence failed size or SHA-256 verification")

        source_line = await self.session.scalar(
            select(BankStatementImportLine).where(
                BankStatementImportLine.organization_id == organization_id,
                BankStatementImportLine.statement_import_id == transaction.source_import_id,
                BankStatementImportLine.bank_transaction_id == transaction.id,
                BankStatementImportLine.external_id == transaction.external_id,
            )
        )
        if (
            source_line is None
            or source_line.status != "IMPORTED"
            or source_line.row_hash != transaction.row_hash
        ):
            raise self._conflict("The imported source row no longer matches the immutable bank transaction")

        proposal = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent).where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
                SupplierPaymentBankReconciliationEvent.id == confirmation.previous_event_id,
            )
        )
        if proposal is None or proposal.event_type != "PROPOSED" or not proposal.evidence_json:
            raise self._conflict("The confirmed reconciliation has no retained proposal evidence")
        try:
            proposal_evidence = json.loads(proposal.evidence_json)
            proposal_payment = proposal_evidence["payment"]
            proposal_bank = proposal_evidence["bank"]
        except (TypeError, ValueError, KeyError):
            raise self._conflict("The confirmed reconciliation proposal evidence is invalid")
        if (
            proposal_payment.get("payment_id") != payment.id
            or proposal_payment.get("supplier_id") != payment.supplier_id
            or proposal_payment.get("supplier_code_snapshot") != payment.supplier_code_snapshot
            or proposal_payment.get("supplier_name_snapshot") != payment.supplier_name_snapshot
            or proposal_payment.get("payment_reference") != payment.payment_reference
            or proposal_payment.get("payment_date") != payment.payment_date.isoformat()
            or proposal_payment.get("amount") != str(Decimal(payment.amount).quantize(CENT))
            or proposal_payment.get("currency_code") != payment.currency_code
            or proposal_bank.get("bank_transaction_id") != transaction.id
            or proposal_bank.get("treasury_bank_account_id") != transaction.treasury_bank_account_id
            or proposal_bank.get("transaction_date") != transaction.transaction_date.isoformat()
            or proposal_bank.get("amount") != str(Decimal(transaction.amount).quantize(CENT))
            or proposal_bank.get("currency_code") != bank_account.currency_code
            or proposal_bank.get("source_import_id") != import_record.id
            or proposal_bank.get("source_format_version") != import_record.format_version
            or proposal_bank.get("source_content_hash") != source_hash
            or proposal_bank.get("source_line_number") != source_line.line_number
            or proposal_bank.get("source_row_hash") != source_line.row_hash
        ):
            raise self._conflict("Current payment or bank evidence differs from the confirmed proposal snapshot")

        amount = abs(Decimal(transaction.amount)).quantize(CENT)
        if (
            Decimal(transaction.amount) >= ZERO
            or amount != Decimal(payment.amount).quantize(CENT)
            or transaction.transaction_date != payment.payment_date
            or bank_account.currency_code != payment.currency_code
        ):
            raise self._conflict(
                "Supplier payment and bank debit no longer satisfy exact amount, date and currency equality"
            )

        entry = await self.session.scalar(
            select(JournalEntry)
            .options(selectinload(JournalEntry.lines))
            .where(
                JournalEntry.organization_id == organization_id,
                JournalEntry.id == journal_entry_id,
            )
            .with_for_update()
        )
        if entry is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Journal entry not found")
        if (
            entry.status != JournalEntryStatus.POSTED
            or entry.posted_at is None
            or entry.posted_by is None
            or entry.created_by is None
            or entry.created_by == entry.posted_by
        ):
            raise self._conflict("Only a POSTED journal entry with completed maker-checker metadata can be linked")
        if entry.entry_date != transaction.transaction_date:
            raise self._conflict("Journal entry date must equal the supplier bank-debit date")

        period = await self.session.scalar(
            select(FiscalPeriod).where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == entry.fiscal_period_id,
            )
        )
        if period is None or not (period.start_date <= entry.entry_date <= period.end_date):
            raise self._conflict("Journal entry date is outside its tenant-owned fiscal period")

        ledger_rows = list(
            (
                await self.session.scalars(
                    select(LedgerPosting)
                    .where(
                        LedgerPosting.organization_id == organization_id,
                        LedgerPosting.journal_entry_id == entry.id,
                    )
                    .order_by(LedgerPosting.line_number)
                )
            ).all()
        )
        if len(entry.lines) < 2 or len(ledger_rows) != len(entry.lines):
            raise self._conflict("Posted journal entry does not have a complete ledger-posting set")

        postings_by_source_line = {posting.journal_entry_line_id: posting for posting in ledger_rows}
        for line in entry.lines:
            posting = postings_by_source_line.get(line.id)
            if (
                posting is None
                or posting.account_id != line.account_id
                or Decimal(posting.debit) != Decimal(line.debit)
                or Decimal(posting.credit) != Decimal(line.credit)
            ):
                raise self._conflict("Ledger postings do not reproduce the posted journal-entry lines")

        # The bank credit alone is not sufficient evidence that this is the
        # accounting entry for this supplier payment. Its debit side must
        # reproduce the approved payable accounts of the invoices actually
        # settled by the payment allocations.
        allocation_rows = (
            await self.session.execute(
                select(
                    SupplierPaymentAllocation,
                    SupplierInvoice.status,
                    SupplierInvoiceAccountingCoding.payable_account_id,
                    SupplierInvoiceAccountingCoding.currency_code_snapshot,
                    Account.is_active,
                )
                .join(
                    SupplierInvoice,
                    (SupplierInvoice.organization_id == SupplierPaymentAllocation.organization_id)
                    & (SupplierInvoice.id == SupplierPaymentAllocation.invoice_id),
                )
                .join(
                    SupplierInvoiceAccountingCoding,
                    (SupplierInvoiceAccountingCoding.organization_id == SupplierPaymentAllocation.organization_id)
                    & (SupplierInvoiceAccountingCoding.invoice_id == SupplierPaymentAllocation.invoice_id)
                    & (SupplierInvoiceAccountingCoding.status == "APPROVED"),
                )
                .join(
                    Account,
                    (Account.organization_id == SupplierInvoiceAccountingCoding.organization_id)
                    & (Account.id == SupplierInvoiceAccountingCoding.payable_account_id),
                )
                .where(
                    SupplierPaymentAllocation.organization_id == organization_id,
                    SupplierPaymentAllocation.payment_id == payment_id,
                )
                .order_by(SupplierPaymentAllocation.id)
            )
        ).all()
        allocation_count = await self.session.scalar(
            select(func.count(SupplierPaymentAllocation.id)).where(
                SupplierPaymentAllocation.organization_id == organization_id,
                SupplierPaymentAllocation.payment_id == payment_id,
            )
        )
        if not allocation_rows or len(allocation_rows) != allocation_count:
            raise self._conflict(
                "Every supplier-payment allocation must reference an invoice with approved accounting coding"
            )

        allocated_total = ZERO
        expected_payable_debits: dict[str, Decimal] = {}
        for allocation, invoice_status, payable_account_id, coding_currency, account_active in allocation_rows:
            allocation_amount = Decimal(allocation.amount).quantize(CENT)
            if (
                invoice_status != SupplierInvoiceStatus.APPROVED
                or coding_currency != payment.currency_code
                or not account_active
            ):
                raise self._conflict(
                    "Supplier-payment allocations require approved invoices and active, currency-consistent payable coding"
                )
            allocated_total += allocation_amount
            expected_payable_debits[payable_account_id] = (
                expected_payable_debits.get(payable_account_id, ZERO) + allocation_amount
            )

        if allocated_total != Decimal(payment.amount).quantize(CENT):
            raise self._conflict(
                "A supplier payment must be fully allocated before its bank debit can be linked to the ledger"
            )

        if not self._payable_debits_match(
            expected_payable_debits,
            ledger_rows,
            bank_account.ledger_account_id,
        ):
            raise self._conflict(
                "Supplier-payment journal debits must match approved payable accounts without unrelated debit or credit lines"
            )

        # Exact account-level comparison is performed by the helper above.

        bank_lines = [posting for posting in ledger_rows if posting.account_id == bank_account.ledger_account_id]
        total_debit = sum((Decimal(posting.debit) for posting in ledger_rows), ZERO)
        total_credit = sum((Decimal(posting.credit) for posting in ledger_rows), ZERO)
        non_bank_credit = sum(
            (
                Decimal(posting.credit)
                for posting in ledger_rows
                if posting.account_id != bank_account.ledger_account_id
            ),
            ZERO,
        )
        if (
            len(bank_lines) != 1
            or Decimal(bank_lines[0].debit) != ZERO
            or Decimal(bank_lines[0].credit) != amount
            or total_debit != amount
            or total_credit != amount
            or non_bank_credit != ZERO
        ):
            raise self._conflict(
                "Posted supplier-payment entry must credit the mapped bank account exactly once and balance the same total"
            )

        customer_link_exists = await self.session.scalar(
            select(BankReconciliationLedgerLink.id).where(
                BankReconciliationLedgerLink.organization_id == organization_id,
                BankReconciliationLedgerLink.journal_entry_id == entry.id,
            ).limit(1)
        )
        if customer_link_exists is not None:
            raise self._conflict("Journal entry is already linked to a customer bank reconciliation")

        prior_journal_link = await self.session.scalar(
            select(SupplierPaymentBankReconciliationLedgerLink.id).where(
                SupplierPaymentBankReconciliationLedgerLink.organization_id == organization_id,
                SupplierPaymentBankReconciliationLedgerLink.journal_entry_id == entry.id,
            ).limit(1)
        )
        if prior_journal_link is not None:
            raise self._conflict("Journal entry has already been used by a supplier reconciliation ledger link")

        latest_link = await self.session.scalar(
            select(SupplierPaymentBankReconciliationLedgerLink)
            .where(
                SupplierPaymentBankReconciliationLedgerLink.organization_id == organization_id,
                SupplierPaymentBankReconciliationLedgerLink.reconciliation_event_id == confirmation_event_id,
            )
            .order_by(desc(SupplierPaymentBankReconciliationLedgerLink.link_sequence))
            .limit(1)
            .with_for_update()
        )
        if latest_link is None:
            link_sequence = 1
            previous_link_id = None
        else:
            previous_status = await self.session.scalar(
                select(JournalEntry.status)
                .where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == latest_link.journal_entry_id,
                )
                .with_for_update()
            )
            if previous_status != JournalEntryStatus.REVERSED:
                raise self._conflict(
                    "The previous linked journal entry must be reversed before a replacement link can be created"
                )
            link_sequence = latest_link.link_sequence + 1
            previous_link_id = latest_link.id

        evidence = {
            "reconciliation_event_id": confirmation.id,
            "proposal_evidence_sha256": hashlib.sha256(proposal.evidence_json.encode("utf-8")).hexdigest(),
            "payment": {
                "payment_id": payment.id,
                "supplier_id": payment.supplier_id,
                "supplier_code_snapshot": payment.supplier_code_snapshot,
                "supplier_name_snapshot": payment.supplier_name_snapshot,
                "payment_reference": payment.payment_reference,
                "payment_date": payment.payment_date.isoformat(),
                "amount": str(Decimal(payment.amount).quantize(CENT)),
                "currency_code": payment.currency_code,
            },
            "bank": {
                "bank_transaction_id": transaction.id,
                "treasury_bank_account_id": transaction.treasury_bank_account_id,
                "ledger_account_id": bank_account.ledger_account_id,
                "transaction_date": transaction.transaction_date.isoformat(),
                "signed_amount": str(Decimal(transaction.amount).quantize(CENT)),
                "amount": str(amount),
                "currency_code": bank_account.currency_code,
                "external_id": transaction.external_id,
                "reference": transaction.reference,
                "source_import_id": import_record.id,
                "source_filename": import_record.source_filename,
                "source_format_version": import_record.format_version,
                "source_content_hash": source_hash,
                "source_line_number": source_line.line_number,
                "source_row_hash": source_line.row_hash,
            },
            "journal_entry": {
                "id": entry.id,
                "entry_date": entry.entry_date.isoformat(),
                "status": self._status_value(entry.status),
                "posted_at": entry.posted_at.isoformat(),
                "posted_by": entry.posted_by,
                "created_by": entry.created_by,
                "lines": [
                    {
                        "journal_entry_line_id": posting.journal_entry_line_id,
                        "account_id": posting.account_id,
                        "debit": str(posting.debit),
                        "credit": str(posting.credit),
                    }
                    for posting in ledger_rows
                ],
            },
            "verification": {
                "source_sha256_verified": True,
                "source_row_matches_transaction": True,
                "journal_lines_match_ledger_postings": True,
                "bank_credit_matches_statement_amount": True,
                "total_debit_matches_statement_amount": True,
                "total_credit_matches_statement_amount": True,
                "supplier_payable_debits_match_approved_allocations": True,
            },
        }
        evidence_json = json.dumps(
            evidence,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        link = SupplierPaymentBankReconciliationLedgerLink(
            id=str(uuid4()),
            organization_id=organization_id,
            reconciliation_event_id=confirmation_event_id,
            journal_entry_id=entry.id,
            link_sequence=link_sequence,
            previous_link_id=previous_link_id,
            actor_id=actor_id,
            idempotency_key=key,
            request_hash=request_hash,
            linked_at=datetime.now(timezone.utc),
            evidence_json=evidence_json,
        )
        self.session.add(link)
        try:
            await self.session.flush()
            evidence_hash = hashlib.sha256(evidence_json.encode("utf-8")).hexdigest()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="SUPPLIER_PAYMENT_BANK_RECONCILIATION_LEDGER_LINKED",
                ),
                entity_type="supplier_payment_bank_reconciliation_ledger_link",
                entity_id=link.id,
                payload={
                    "link_id": link.id,
                    "supplier_payment_id": payment_id,
                    "bank_transaction_id": bank_transaction_id,
                    "reconciliation_event_id": confirmation_event_id,
                    "journal_entry_id": entry.id,
                    "link_sequence": link_sequence,
                    "previous_link_id": previous_link_id,
                    "evidence_sha256": evidence_hash,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            existing = await self.session.scalar(
                select(SupplierPaymentBankReconciliationLedgerLink).where(
                    SupplierPaymentBankReconciliationLedgerLink.organization_id == organization_id,
                    SupplierPaymentBankReconciliationLedgerLink.reconciliation_event_id == confirmation_event_id,
                    SupplierPaymentBankReconciliationLedgerLink.actor_id == actor_id,
                    SupplierPaymentBankReconciliationLedgerLink.idempotency_key == key,
                )
            )
            if existing is not None and existing.request_hash == request_hash:
                existing_status = await self.session.scalar(
                    select(JournalEntry.status).where(
                        JournalEntry.organization_id == organization_id,
                        JournalEntry.id == existing.journal_entry_id,
                    )
                )
                if existing_status is not None:
                    return self._serialize(existing, payment_id, bank_transaction_id, existing_status)
            raise self._conflict(
                "Supplier payment ledger link conflicts with the current reconciliation or accounting state"
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        await self.session.refresh(link)
        return self._serialize(link, payment_id, bank_transaction_id, entry.status)

    async def list_links(
        self,
        organization_id: str,
        payment_id: str,
        bank_transaction_id: str,
        confirmation_event_id: str,
    ) -> list[dict]:
        payment = await self.session.scalar(
            select(SupplierPayment).where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.id == payment_id,
            )
        )
        if payment is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Supplier payment not found")

        confirmation = await self.session.scalar(
            select(SupplierPaymentBankReconciliationEvent).where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.bank_transaction_id == bank_transaction_id,
                SupplierPaymentBankReconciliationEvent.id == confirmation_event_id,
                SupplierPaymentBankReconciliationEvent.supplier_payment_id == payment_id,
            )
        )
        if confirmation is None or confirmation.event_type != "CONFIRMED":
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Supplier reconciliation confirmation not found",
            )

        rows = (
            await self.session.execute(
                select(
                    SupplierPaymentBankReconciliationLedgerLink,
                    JournalEntry.status,
                )
                .join(
                    JournalEntry,
                    (JournalEntry.organization_id == SupplierPaymentBankReconciliationLedgerLink.organization_id)
                    & (JournalEntry.id == SupplierPaymentBankReconciliationLedgerLink.journal_entry_id),
                )
                .where(
                    SupplierPaymentBankReconciliationLedgerLink.organization_id == organization_id,
                    SupplierPaymentBankReconciliationLedgerLink.reconciliation_event_id == confirmation_event_id,
                )
                .order_by(SupplierPaymentBankReconciliationLedgerLink.link_sequence)
            )
        ).all()
        return [
            self._serialize(link, payment_id, bank_transaction_id, entry_status)
            for link, entry_status in rows
        ]
