import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, undefer

from app.services.accounting.fiscal_period_mutation_guard import lock_open_fiscal_periods_for_dates
from app.audit.audit_context import AuditContext
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.accounting.ledger_posting import LedgerPosting
from app.models.customer_receipt import CustomerReceipt
from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_reconciliation_event import BankReconciliationEvent
from app.models.treasury.bank_reconciliation_ledger_link import (
    BankReconciliationLedgerLink,
)
from app.models.treasury.bank_statement_import import BankStatementImport
from app.models.treasury.bank_transaction import BankTransaction
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.repositories.treasury.bank_reconciliation_ledger_link_repository import (
    BankReconciliationLedgerLinkRepository,
)


class CustomerReceiptLedgerLinkService:
    """Link a confirmed bank/receipt match to an already-posted journal entry."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = BankReconciliationLedgerLinkRepository(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _request_hash(
        organization_id: str,
        reconciliation_event_id: str,
        journal_entry_id: str,
    ) -> str:
        payload = {
            "organization_id": organization_id,
            "reconciliation_event_id": reconciliation_event_id,
            "journal_entry_id": journal_entry_id,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _conflict(detail: str) -> HTTPException:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    @staticmethod
    def _serialize(
        link: BankReconciliationLedgerLink,
        journal_entry_status: JournalEntryStatus | str,
    ) -> dict:
        status_value = (
            journal_entry_status.value
            if isinstance(journal_entry_status, JournalEntryStatus)
            else str(journal_entry_status)
        )
        return {
            "id": link.id,
            "organization_id": link.organization_id,
            "reconciliation_event_id": link.reconciliation_event_id,
            "journal_entry_id": link.journal_entry_id,
            "journal_entry_status": status_value,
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
        treasury_bank_account_id: str,
        transaction_id: str,
        confirmation_event_id: str,
        journal_entry_id: str,
        idempotency_key: str,
    ) -> dict:
        # Resolve immutable source identifiers and exact retries without row locks.
        transaction = await self.session.scalar(
            select(BankTransaction).where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.treasury_bank_account_id == treasury_bank_account_id,
                BankTransaction.id == transaction_id,
            )
        )
        if transaction is None:
            raise HTTPException(status_code=404, detail="Bank transaction not found")

        confirmation = await self.session.scalar(
            select(BankReconciliationEvent).where(
                BankReconciliationEvent.organization_id == organization_id,
                BankReconciliationEvent.bank_transaction_id == transaction_id,
                BankReconciliationEvent.id == confirmation_event_id,
            )
        )
        if confirmation is None:
            raise HTTPException(status_code=404, detail="Reconciliation confirmation not found")

        request_hash = self._request_hash(
            organization_id,
            confirmation_event_id,
            journal_entry_id,
        )

        async def existing_link_response() -> dict | None:
            existing = await self.repository.get_by_idempotency_key(
                organization_id,
                confirmation_event_id,
                actor_id,
                idempotency_key,
            )
            if existing is None:
                return None
            if (
                existing.request_hash != request_hash
                or existing.journal_entry_id != journal_entry_id
            ):
                raise self._conflict(
                    "Idempotency key was already used for a different ledger link"
                )
            existing_status = await self.session.scalar(
                select(JournalEntry.status).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == existing.journal_entry_id,
                )
            )
            if existing_status is None:
                raise self._conflict("Linked journal entry is no longer available")
            return self._serialize(existing, existing_status)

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
                BankTransaction.treasury_bank_account_id == treasury_bank_account_id,
                BankTransaction.id == transaction_id,
            )
            .with_for_update()
        )
        if transaction is None:
            raise HTTPException(status_code=404, detail="Bank transaction not found")

        confirmation = await self.session.scalar(
            select(BankReconciliationEvent)
            .where(
                BankReconciliationEvent.organization_id == organization_id,
                BankReconciliationEvent.bank_transaction_id == transaction_id,
                BankReconciliationEvent.id == confirmation_event_id,
            )
            .with_for_update()
        )
        if confirmation is None:
            raise HTTPException(status_code=404, detail="Reconciliation confirmation not found")

        existing_response = await existing_link_response()
        if existing_response is not None:
            return existing_response

        latest_reconciliation_event = await self.session.scalar(
            select(BankReconciliationEvent)
            .where(
                BankReconciliationEvent.organization_id == organization_id,
                BankReconciliationEvent.bank_transaction_id == transaction_id,
            )
            .order_by(desc(BankReconciliationEvent.event_sequence))
            .limit(1)
        )
        if (
            confirmation.event_type != "CONFIRMED"
            or latest_reconciliation_event is None
            or latest_reconciliation_event.id != confirmation.id
        ):
            raise self._conflict(
                "Only the latest active confirmed reconciliation can be linked to accounting"
            )
        if confirmation.actor_id == actor_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="The reconciliation confirmer cannot create its ledger link",
            )

        bank_account = await self.session.scalar(
            select(TreasuryBankAccount).where(
                TreasuryBankAccount.organization_id == organization_id,
                TreasuryBankAccount.id == treasury_bank_account_id,
            )
        )
        receipt = await self.session.scalar(
            select(CustomerReceipt).where(
                CustomerReceipt.organization_id == organization_id,
                CustomerReceipt.id == confirmation.receipt_id,
            )
        )
        if bank_account is None or receipt is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bank account or customer receipt not found",
            )

        import_record = await self.session.scalar(
            select(BankStatementImport)
            .options(undefer(BankStatementImport.source_content))
            .where(
                BankStatementImport.organization_id == organization_id,
                BankStatementImport.id == transaction.source_import_id,
                BankStatementImport.treasury_bank_account_id == treasury_bank_account_id,
            )
        )
        if (
            import_record is None
            or import_record.source_content is None
            or import_record.source_size_bytes != len(import_record.source_content)
        ):
            raise self._conflict(
                "The original bank statement evidence is unavailable or inconsistent"
            )
        source_hash = hashlib.sha256(import_record.source_content).hexdigest()
        if source_hash != import_record.content_hash:
            raise self._conflict("The retained bank statement evidence failed SHA-256 verification")

        amount = Decimal(transaction.amount)
        if (
            amount <= 0
            or amount != Decimal(receipt.amount)
            or receipt.currency_code != bank_account.currency_code
        ):
            raise self._conflict(
                "The confirmed receipt and bank movement no longer satisfy the exact amount/currency contract"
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
            raise HTTPException(status_code=404, detail="Journal entry not found")
        if (
            entry.status != JournalEntryStatus.POSTED
            or entry.posted_at is None
            or entry.posted_by is None
            or entry.created_by is None
            or entry.created_by == entry.posted_by
        ):
            raise self._conflict(
                "Only a posted journal entry with completed maker-checker metadata can be linked"
            )
        if entry.entry_date != transaction.transaction_date:
            raise self._conflict(
                "Journal entry date must equal the bank transaction date"
            )

        period = await self.session.scalar(
            select(FiscalPeriod).where(
                FiscalPeriod.organization_id == organization_id,
                FiscalPeriod.id == entry.fiscal_period_id,
            )
        )
        if (
            period is None
            or not (period.start_date <= entry.entry_date <= period.end_date)
        ):
            raise self._conflict(
                "Journal entry date is outside its tenant-owned fiscal period"
            )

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
            raise self._conflict(
                "Posted journal entry does not have a complete ledger-posting set"
            )

        postings_by_source_line = {
            posting.journal_entry_line_id: posting for posting in ledger_rows
        }
        for line in entry.lines:
            posting = postings_by_source_line.get(line.id)
            if (
                posting is None
                or posting.account_id != line.account_id
                or Decimal(posting.debit) != Decimal(line.debit)
                or Decimal(posting.credit) != Decimal(line.credit)
            ):
                raise self._conflict(
                    "Ledger postings do not reproduce the posted journal-entry lines"
                )

        bank_lines = [
            posting
            for posting in ledger_rows
            if posting.account_id == bank_account.ledger_account_id
        ]
        total_debit = sum(
            (Decimal(posting.debit) for posting in ledger_rows),
            Decimal("0.00"),
        )
        total_credit = sum(
            (Decimal(posting.credit) for posting in ledger_rows),
            Decimal("0.00"),
        )
        non_bank_debit = sum(
            (
                Decimal(posting.debit)
                for posting in ledger_rows
                if posting.account_id != bank_account.ledger_account_id
            ),
            Decimal("0.00"),
        )
        if (
            len(bank_lines) != 1
            or Decimal(bank_lines[0].debit) != amount
            or Decimal(bank_lines[0].credit) != Decimal("0.00")
            or total_debit != amount
            or total_credit != amount
            or non_bank_debit != Decimal("0.00")
        ):
            raise self._conflict(
                "Posted journal entry must debit the mapped bank account exactly once and credit the same total"
            )

        latest_link = await self.repository.get_latest_for_update(
            organization_id,
            confirmation_event_id,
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
                    "A ledger link already exists; the previous journal entry must be reversed before replacement"
                )
            link_sequence = latest_link.link_sequence + 1
            previous_link_id = latest_link.id

        evidence = {
            "reconciliation_event_id": confirmation.id,
            "bank": {
                "transaction_id": transaction.id,
                "treasury_bank_account_id": treasury_bank_account_id,
                "ledger_account_id": bank_account.ledger_account_id,
                "transaction_date": transaction.transaction_date.isoformat(),
                "amount": str(amount),
                "currency_code": bank_account.currency_code,
                "source_import_id": import_record.id,
                "source_filename": import_record.source_filename,
                "source_content_hash": source_hash,
            },
            "receipt": {
                "receipt_id": receipt.id,
                "receipt_number": receipt.receipt_number,
                "customer_id": receipt.customer_id,
                "receipt_date": receipt.receipt_date.isoformat(),
                "amount": str(receipt.amount),
                "currency_code": receipt.currency_code,
            },
            "journal_entry": {
                "id": entry.id,
                "entry_date": entry.entry_date.isoformat(),
                "status": entry.status.value,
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
                "journal_lines_match_ledger_postings": True,
                "bank_debit_matches_statement_amount": True,
                "total_credit_matches_statement_amount": True,
            },
        }
        evidence_json = json.dumps(
            evidence,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        link = BankReconciliationLedgerLink(
            id=str(uuid4()),
            organization_id=organization_id,
            reconciliation_event_id=confirmation_event_id,
            journal_entry_id=entry.id,
            link_sequence=link_sequence,
            previous_link_id=previous_link_id,
            actor_id=actor_id,
            idempotency_key=idempotency_key,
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
                    action="BANK_RECONCILIATION_LEDGER_LINKED",
                ),
                entity_type="bank_reconciliation_ledger_link",
                entity_id=link.id,
                payload={
                    "link_id": link.id,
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
            existing = await self.repository.get_by_idempotency_key(
                organization_id,
                confirmation_event_id,
                actor_id,
                idempotency_key,
            )
            if existing is not None and existing.request_hash == request_hash:
                existing_status = await self.session.scalar(
                    select(JournalEntry.status).where(
                        JournalEntry.organization_id == organization_id,
                        JournalEntry.id == existing.journal_entry_id,
                    )
                )
                if existing_status is not None:
                    return self._serialize(existing, existing_status)
            raise self._conflict(
                "The ledger link conflicts with the current reconciliation or accounting state"
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        await self.session.refresh(link)
        return self._serialize(link, entry.status)

    async def list_links(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        confirmation_event_id: str,
    ) -> list[dict]:
        transaction = await self.session.scalar(
            select(BankTransaction).where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.treasury_bank_account_id == treasury_bank_account_id,
                BankTransaction.id == transaction_id,
            )
        )
        if transaction is None:
            raise HTTPException(status_code=404, detail="Bank transaction not found")
        confirmation = await self.session.scalar(
            select(BankReconciliationEvent).where(
                BankReconciliationEvent.organization_id == organization_id,
                BankReconciliationEvent.bank_transaction_id == transaction_id,
                BankReconciliationEvent.id == confirmation_event_id,
            )
        )
        if confirmation is None:
            raise HTTPException(status_code=404, detail="Reconciliation event not found")

        links = await self.repository.list_for_event(
            organization_id,
            confirmation_event_id,
        )
        result = []
        for link in links:
            entry_status = await self.session.scalar(
                select(JournalEntry.status).where(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == link.journal_entry_id,
                )
            )
            if entry_status is None:
                raise self._conflict("A linked journal entry is no longer available")
            result.append(self._serialize(link, entry_status))
        return result
