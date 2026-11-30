import json

from fastapi import HTTPException, status
from sqlalchemy import and_, case, desc, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.supplier_payment import (
    SupplierPayment,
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
from app.models.treasury.bank_transaction import BankTransaction


class SupplierPaymentReconciliationStatusService:
    """Read one consistent snapshot of a supplier payment's latest reconciliation cycle."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @staticmethod
    def _conflict(detail: str) -> HTTPException:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    @staticmethod
    def _status_value(value: JournalEntryStatus | str) -> str:
        return value.value if isinstance(value, JournalEntryStatus) else str(value)

    @staticmethod
    def _serialize_event(event: SupplierPaymentBankReconciliationEvent) -> dict:
        try:
            evidence = json.loads(event.evidence_json) if event.evidence_json else None
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The latest supplier reconciliation event contains invalid evidence",
            ) from exc
        return {
            "id": event.id,
            "organization_id": event.organization_id,
            "bank_transaction_id": event.bank_transaction_id,
            "supplier_payment_id": event.supplier_payment_id,
            "event_sequence": event.event_sequence,
            "event_type": event.event_type,
            "previous_event_id": event.previous_event_id,
            "actor_id": event.actor_id,
            "idempotency_key": event.idempotency_key,
            "occurred_at": event.occurred_at,
            "reason": event.reason,
            "matching_basis": event.matching_basis,
            "evidence": evidence,
        }

    async def get_status(self, organization_id: str, payment_id: str) -> dict:
        """Return payment, latest event, bank movement and latest ledger link in one SQL snapshot."""
        latest_event = aliased(SupplierPaymentBankReconciliationEvent)
        latest_link = aliased(SupplierPaymentBankReconciliationLedgerLink)

        latest_event_id = (
            select(SupplierPaymentBankReconciliationEvent.id)
            .where(
                SupplierPaymentBankReconciliationEvent.organization_id == organization_id,
                SupplierPaymentBankReconciliationEvent.supplier_payment_id == SupplierPayment.id,
            )
            .order_by(
                desc(SupplierPaymentBankReconciliationEvent.occurred_at),
                desc(SupplierPaymentBankReconciliationEvent.event_sequence),
                desc(SupplierPaymentBankReconciliationEvent.id),
            )
            .limit(1)
            .correlate(SupplierPayment)
            .scalar_subquery()
        )
        confirmation_event_id = case(
            (latest_event.event_type == "CONFIRMED", latest_event.id),
            (latest_event.event_type == "REVERSED", latest_event.previous_event_id),
            else_=None,
        )
        latest_link_id = (
            select(SupplierPaymentBankReconciliationLedgerLink.id)
            .where(
                SupplierPaymentBankReconciliationLedgerLink.organization_id == organization_id,
                SupplierPaymentBankReconciliationLedgerLink.reconciliation_event_id
                == confirmation_event_id,
            )
            .order_by(desc(SupplierPaymentBankReconciliationLedgerLink.link_sequence))
            .limit(1)
            .correlate(latest_event)
            .scalar_subquery()
        )
        payment_reversed = (
            select(SupplierPaymentReversal.id)
            .where(
                SupplierPaymentReversal.organization_id == organization_id,
                SupplierPaymentReversal.payment_id == SupplierPayment.id,
            )
            .limit(1)
            .correlate(SupplierPayment)
            .exists()
        )

        statement = (
            select(
                SupplierPayment,
                latest_event,
                BankTransaction,
                TreasuryBankAccount.currency_code,
                latest_link,
                JournalEntry.status,
                payment_reversed,
            )
            .select_from(SupplierPayment)
            .outerjoin(
                latest_event,
                and_(
                    latest_event.organization_id == organization_id,
                    latest_event.id == latest_event_id,
                ),
            )
            .outerjoin(
                BankTransaction,
                and_(
                    BankTransaction.organization_id == organization_id,
                    BankTransaction.id == latest_event.bank_transaction_id,
                ),
            )
            .outerjoin(
                TreasuryBankAccount,
                and_(
                    TreasuryBankAccount.organization_id == organization_id,
                    TreasuryBankAccount.id == BankTransaction.treasury_bank_account_id,
                ),
            )
            .outerjoin(
                latest_link,
                and_(
                    latest_link.organization_id == organization_id,
                    latest_link.id == latest_link_id,
                ),
            )
            .outerjoin(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == latest_link.journal_entry_id,
                ),
            )
            .where(
                SupplierPayment.organization_id == organization_id,
                SupplierPayment.id == payment_id,
            )
        )
        row = (await self.session.execute(statement)).one_or_none()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Supplier payment not found",
            )

        payment, event, transaction, bank_currency, link, entry_status, is_reversed = row
        if event is not None and (transaction is None or bank_currency is None):
            raise self._conflict("The latest supplier reconciliation references an unavailable bank transaction")
        if link is not None and entry_status is None:
            raise self._conflict("The latest supplier ledger link references an unavailable journal entry")

        entry_status_value = self._status_value(entry_status) if entry_status is not None else None
        if payment.payment_method != SupplierPaymentMethod.BANK_TRANSFER.value:
            if event is not None or link is not None:
                raise self._conflict("A non-bank supplier payment has bank-reconciliation records")
            reconciliation_status = "NOT_APPLICABLE"
        elif event is None:
            reconciliation_status = "UNMATCHED"
        elif event.event_type == "PROPOSED":
            reconciliation_status = "PROPOSAL_PENDING"
        elif event.event_type == "REJECTED":
            reconciliation_status = "REJECTED"
        elif event.event_type == "REVERSED":
            if link is not None and entry_status_value != "REVERSED":
                raise self._conflict(
                    "A reversed supplier reconciliation has a linked journal entry that is not reversed"
                )
            reconciliation_status = "REVERSED"
        elif event.event_type == "CONFIRMED":
            if link is None:
                reconciliation_status = "CONFIRMED_NOT_LINKED"
            elif entry_status_value == "POSTED":
                reconciliation_status = "LINKED_TO_POSTED_ENTRY"
            elif entry_status_value == "REVERSED":
                reconciliation_status = "LINKED_ENTRY_REVERSED"
            else:
                raise self._conflict(
                    "The latest supplier reconciliation ledger link has an unexpected journal-entry status"
                )
        else:
            raise self._conflict("The latest supplier reconciliation event has an unsupported type")

        if is_reversed and event is not None and event.event_type in {"PROPOSED", "CONFIRMED"}:
            raise self._conflict("A reversed supplier payment still has an active bank reconciliation")

        bank_transaction = None
        if transaction is not None:
            bank_transaction = {
                "id": transaction.id,
                "treasury_bank_account_id": transaction.treasury_bank_account_id,
                "transaction_date": transaction.transaction_date,
                "amount": transaction.amount,
                "currency_code": bank_currency,
                "external_id": transaction.external_id,
                "reference": transaction.reference,
            }

        latest_link = None
        if link is not None:
            latest_link = {
                "id": link.id,
                "reconciliation_event_id": link.reconciliation_event_id,
                "journal_entry_id": link.journal_entry_id,
                "journal_entry_status": entry_status_value,
                "link_sequence": link.link_sequence,
                "previous_link_id": link.previous_link_id,
                "actor_id": link.actor_id,
                "linked_at": link.linked_at,
            }

        return {
            "organization_id": organization_id,
            "supplier_payment_id": payment.id,
            "supplier_id": payment.supplier_id,
            "supplier_code_snapshot": payment.supplier_code_snapshot,
            "supplier_name_snapshot": payment.supplier_name_snapshot,
            "payment_reference": payment.payment_reference,
            "payment_date": payment.payment_date,
            "amount": payment.amount,
            "currency_code": payment.currency_code,
            "payment_method": payment.payment_method,
            "payment_reversed": bool(is_reversed),
            "status": reconciliation_status,
            "bank_transaction": bank_transaction,
            "latest_event": self._serialize_event(event) if event is not None else None,
            "latest_ledger_link": latest_link,
        }
