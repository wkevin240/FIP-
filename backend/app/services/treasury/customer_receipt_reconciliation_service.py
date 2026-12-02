import base64
import binascii
import hashlib
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import and_, case, desc, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.services.accounting.fiscal_period_mutation_guard import lock_open_fiscal_periods_for_dates
from app.audit.audit_context import AuditContext
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_reconciliation_event import BankReconciliationEvent
from app.models.treasury.bank_transaction import BankTransaction
from app.models.treasury.bank_reconciliation_ledger_link import (
    BankReconciliationLedgerLink,
)
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.repositories.treasury.bank_reconciliation_event_repository import (
    BankReconciliationEventRepository,
)
from app.services.treasury.customer_receipt_matching_service import (
    CustomerReceiptBankMatchingService,
)


class CustomerReceiptReconciliationService:
    """Persist human decisions without mutating bank or receipt source records."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = BankReconciliationEventRepository(session)
        self.preview_service = CustomerReceiptBankMatchingService(session)
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _serialize(event: BankReconciliationEvent) -> dict:
        evidence = json.loads(event.evidence_json) if event.evidence_json else None
        return {
            "id": event.id,
            "organization_id": event.organization_id,
            "bank_transaction_id": event.bank_transaction_id,
            "receipt_id": event.receipt_id,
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

    @staticmethod
    def _conflict(detail: str) -> HTTPException:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)

    async def _persist(self, event: BankReconciliationEvent, *, action: str) -> dict:
        self.session.add(event)
        try:
            await self.session.flush()
            evidence_hash = (
                hashlib.sha256(event.evidence_json.encode("utf-8")).hexdigest()
                if event.evidence_json
                else None
            )
            await self.audit_repository.append(
                AuditContext(
                    organization_id=event.organization_id,
                    actor_id=event.actor_id,
                    action=action,
                ),
                entity_type="bank_reconciliation_event",
                entity_id=event.id,
                payload={
                    "event_id": event.id,
                    "bank_transaction_id": event.bank_transaction_id,
                    "receipt_id": event.receipt_id,
                    "event_sequence": event.event_sequence,
                    "event_type": event.event_type,
                    "previous_event_id": event.previous_event_id,
                    "reason": event.reason,
                    "matching_basis": event.matching_basis,
                    "evidence_sha256": evidence_hash,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise self._conflict(
                "The reconciliation event conflicts with the current financial state"
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        await self.session.refresh(event)
        return self._serialize(event)

    async def _existing_event(
        self,
        organization_id: str,
        transaction_id: str,
        actor_id: str,
        idempotency_key: str,
        *,
        expected_type: str,
        previous_event_id: str,
        receipt_id: str | None = None,
        reason: str | None = None,
    ) -> dict | None:
        existing = await self.repository.get_by_idempotency_key(
            organization_id,
            transaction_id,
            actor_id,
            idempotency_key,
        )
        if existing is None:
            return None
        if (
            existing.event_type != expected_type
            or existing.previous_event_id != previous_event_id
            or (receipt_id is not None and existing.receipt_id != receipt_id)
            or existing.reason != reason
        ):
            raise self._conflict("Idempotency key was already used for a different reconciliation event")
        return self._serialize(existing)

    async def propose(
        self,
        organization_id: str,
        actor_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        receipt_id: str,
        idempotency_key: str,
    ) -> dict:
        # Exact retries are read-only and must remain available after close.
        transaction = await self.repository.get_transaction(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")

        existing = await self.repository.get_by_idempotency_key(
            organization_id,
            transaction_id,
            actor_id,
            idempotency_key,
        )
        if existing is not None:
            if existing.event_type == "PROPOSED" and existing.receipt_id == receipt_id:
                return self._serialize(existing)
            raise self._conflict("Idempotency key was already used for a different reconciliation event")

        await lock_open_fiscal_periods_for_dates(
            self.session,
            organization_id,
            [transaction.transaction_date],
        )
        transaction = await self.repository.get_transaction_for_update(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")

        # Re-check after locking to serialize concurrent requests using the same key.
        existing = await self.repository.get_by_idempotency_key(
            organization_id,
            transaction_id,
            actor_id,
            idempotency_key,
        )
        if existing is not None:
            if existing.event_type == "PROPOSED" and existing.receipt_id == receipt_id:
                return self._serialize(existing)
            raise self._conflict("Idempotency key was already used for a different reconciliation event")

        receipt = await self.repository.get_receipt(organization_id, receipt_id)
        if receipt is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Customer receipt not found")

        latest = await self.repository.get_latest_for_update(organization_id, transaction_id)
        if latest is not None and latest.event_type not in {"REJECTED", "REVERSED"}:
            raise self._conflict("This bank transaction already has an unresolved or confirmed reconciliation")

        preview = await self.preview_service.preview(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        candidates = [candidate for candidate in preview.candidates if candidate.receipt_id == receipt_id]
        if (
            preview.status != "CANDIDATE_FOUND"
            or preview.candidate_count != 1
            or len(candidates) != 1
            or not preview.source_available
            or not preview.source_sha256_verified
            or not preview.source_line_available
        ):
            raise self._conflict(
                "A proposal requires one exact receipt candidate and verified original statement "
                "bytes with an imported source row"
            )

        candidate = candidates[0]
        if not (
            candidate.amount_match
            and candidate.date_match
            and candidate.currency_match
            and candidate.match_basis in {"REFERENCE_AMOUNT_DATE", "AMOUNT_DATE"}
        ):
            raise self._conflict("A reconciliation proposal requires exact amount, date and currency equality")

        evidence = {
            "bank": {
                "transaction_id": preview.bank_transaction_id,
                "source_import_id": preview.source_import_id,
                "source_format_version": preview.source_format_version,
                "source_content_hash": preview.source_content_hash,
                "source_available": preview.source_available,
                "source_line_number": preview.source_line_number,
                "source_row_hash": preview.source_row_hash,
                "source_line_status": preview.source_line_status,
                "transaction_date": preview.transaction_date.isoformat(),
                "amount": str(preview.bank_amount),
                "currency_code": preview.currency_code,
                "external_id": preview.external_id,
                "reference": preview.reference,
            },
            "receipt": {
                "receipt_id": candidate.receipt_id,
                "receipt_number": candidate.receipt_number,
                "customer_id": candidate.customer_id,
                "receipt_date": candidate.receipt_date.isoformat(),
                "amount": str(candidate.amount),
                "currency_code": candidate.currency_code,
            },
            "verification": {
                "source_sha256_verified": preview.source_sha256_verified,
                "source_line_provenance_verified": preview.source_line_available,
            },
            "matching_policy": preview.matching_policy,
            "match_basis": candidate.match_basis,
        }
        evidence_json = json.dumps(
            evidence,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        event = BankReconciliationEvent(
            id=str(uuid4()),
            organization_id=organization_id,
            bank_transaction_id=transaction_id,
            receipt_id=receipt_id,
            event_sequence=(latest.event_sequence + 1) if latest is not None else 1,
            event_type="PROPOSED",
            previous_event_id=latest.id if latest is not None else None,
            actor_id=actor_id,
            idempotency_key=idempotency_key,
            occurred_at=datetime.now(timezone.utc),
            reason=None,
            matching_basis=candidate.match_basis,
            evidence_json=evidence_json,
        )
        return await self._persist(event, action="BANK_RECEIPT_MATCH_PROPOSED")

    async def _decide(
        self,
        organization_id: str,
        actor_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        previous_event_id: str,
        idempotency_key: str,
        *,
        expected_previous_type: str,
        event_type: str,
        action: str,
        reason: str | None = None,
    ) -> dict:
        transaction = await self.repository.get_transaction(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")

        existing = await self._existing_event(
            organization_id,
            transaction_id,
            actor_id,
            idempotency_key,
            expected_type=event_type,
            previous_event_id=previous_event_id,
            reason=reason,
        )
        if existing is not None:
            return existing

        await lock_open_fiscal_periods_for_dates(
            self.session,
            organization_id,
            [transaction.transaction_date],
        )
        transaction = await self.repository.get_transaction_for_update(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")

        existing = await self._existing_event(
            organization_id,
            transaction_id,
            actor_id,
            idempotency_key,
            expected_type=event_type,
            previous_event_id=previous_event_id,
            reason=reason,
        )
        if existing is not None:
            return existing

        latest = await self.repository.get_latest_for_update(organization_id, transaction_id)
        if latest is None or latest.id != previous_event_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reconciliation event not found")
        if latest.event_type != expected_previous_type:
            raise self._conflict("The reconciliation event is no longer in a state that accepts this decision")

        # A confirmed reconciliation may already support an immutable ledger link.
        # Keep the bank movement as the serialization root shared with link creation,
        # then lock the latest link and its journal entry before allowing a reversal.
        if event_type == "REVERSED":
            latest_link = await self.session.scalar(
                select(BankReconciliationLedgerLink)
                .where(
                    BankReconciliationLedgerLink.organization_id == organization_id,
                    BankReconciliationLedgerLink.reconciliation_event_id == previous_event_id,
                )
                .order_by(desc(BankReconciliationLedgerLink.link_sequence))
                .limit(1)
                .with_for_update()
            )
            if latest_link is not None:
                linked_entry_status = await self.session.scalar(
                    select(JournalEntry.status)
                    .where(
                        JournalEntry.organization_id == organization_id,
                        JournalEntry.id == latest_link.journal_entry_id,
                    )
                    .with_for_update()
                )
                if linked_entry_status != JournalEntryStatus.REVERSED:
                    raise self._conflict(
                        "The linked journal entry must be reversed before reversing the reconciliation"
                    )

        event = BankReconciliationEvent(
            id=str(uuid4()),
            organization_id=organization_id,
            bank_transaction_id=transaction_id,
            receipt_id=latest.receipt_id,
            event_sequence=latest.event_sequence + 1,
            event_type=event_type,
            previous_event_id=latest.id,
            actor_id=actor_id,
            idempotency_key=idempotency_key,
            occurred_at=datetime.now(timezone.utc),
            reason=reason,
            matching_basis=None,
            evidence_json=None,
        )
        return await self._persist(event, action=action)

    async def confirm(
        self,
        organization_id: str,
        actor_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        proposal_id: str,
        idempotency_key: str,
    ) -> dict:
        return await self._decide(
            organization_id,
            actor_id,
            treasury_bank_account_id,
            transaction_id,
            proposal_id,
            idempotency_key,
            expected_previous_type="PROPOSED",
            event_type="CONFIRMED",
            action="BANK_RECEIPT_MATCH_CONFIRMED",
        )

    async def reject(
        self,
        organization_id: str,
        actor_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        proposal_id: str,
        idempotency_key: str,
        reason: str,
    ) -> dict:
        return await self._decide(
            organization_id,
            actor_id,
            treasury_bank_account_id,
            transaction_id,
            proposal_id,
            idempotency_key,
            expected_previous_type="PROPOSED",
            event_type="REJECTED",
            action="BANK_RECEIPT_MATCH_REJECTED",
            reason=reason,
        )

    async def reverse(
        self,
        organization_id: str,
        actor_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
        confirmation_event_id: str,
        idempotency_key: str,
        reason: str,
    ) -> dict:
        return await self._decide(
            organization_id,
            actor_id,
            treasury_bank_account_id,
            transaction_id,
            confirmation_event_id,
            idempotency_key,
            expected_previous_type="CONFIRMED",
            event_type="REVERSED",
            action="BANK_RECEIPT_MATCH_REVERSED",
            reason=reason,
        )

    async def history(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
    ) -> list[dict]:
        transaction = await self.repository.get_transaction(
            organization_id,
            treasury_bank_account_id,
            transaction_id,
        )
        if transaction is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank transaction not found")
        events = await self.repository.list_for_transaction(organization_id, transaction_id)
        return [self._serialize(event) for event in events]


    async def reconciliation_status(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
    ) -> dict:
        """Return one consistent, read-only snapshot of the latest reconciliation cycle."""
        latest_event = aliased(BankReconciliationEvent)
        latest_link = aliased(BankReconciliationLedgerLink)

        latest_event_id = (
            select(BankReconciliationEvent.id)
            .where(
                BankReconciliationEvent.organization_id == organization_id,
                BankReconciliationEvent.bank_transaction_id == BankTransaction.id,
            )
            .order_by(desc(BankReconciliationEvent.event_sequence))
            .limit(1)
            .correlate(BankTransaction)
            .scalar_subquery()
        )
        confirmation_event_id = case(
            (latest_event.event_type == "CONFIRMED", latest_event.id),
            (latest_event.event_type == "REVERSED", latest_event.previous_event_id),
            else_=None,
        )
        latest_link_id = (
            select(BankReconciliationLedgerLink.id)
            .where(
                BankReconciliationLedgerLink.organization_id == organization_id,
                BankReconciliationLedgerLink.reconciliation_event_id
                == confirmation_event_id,
            )
            .order_by(desc(BankReconciliationLedgerLink.link_sequence))
            .limit(1)
            .correlate(latest_event)
            .scalar_subquery()
        )

        # Events, links and journal status are read in one SQL statement so a
        # concurrent confirmation/reversal cannot produce a mixed lifecycle view.
        statement = (
            select(
                BankTransaction,
                TreasuryBankAccount.currency_code,
                latest_event,
                latest_link,
                JournalEntry.status,
            )
            .select_from(BankTransaction)
            .join(
                TreasuryBankAccount,
                and_(
                    TreasuryBankAccount.organization_id
                    == BankTransaction.organization_id,
                    TreasuryBankAccount.id
                    == BankTransaction.treasury_bank_account_id,
                ),
            )
            .outerjoin(latest_event, latest_event.id == latest_event_id)
            .outerjoin(latest_link, latest_link.id == latest_link_id)
            .outerjoin(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == latest_link.journal_entry_id,
                ),
            )
            .where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.treasury_bank_account_id
                == treasury_bank_account_id,
                BankTransaction.id == transaction_id,
            )
        )
        row = (await self.session.execute(statement)).one_or_none()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Bank transaction not found",
            )

        transaction, currency_code, latest_event_record, latest_link_record, entry_status = row
        entry_status_value = None
        if latest_link_record is not None:
            if entry_status is None:
                raise self._conflict(
                    "The linked journal entry is no longer available"
                )
            entry_status_value = (
                entry_status.value
                if isinstance(entry_status, JournalEntryStatus)
                else str(entry_status)
            )

        if latest_event_record is None:
            reconciliation_status = "UNMATCHED"
        elif latest_event_record.event_type == "PROPOSED":
            reconciliation_status = "PROPOSAL_PENDING"
        elif latest_event_record.event_type == "REJECTED":
            reconciliation_status = "REJECTED"
        elif latest_event_record.event_type == "REVERSED":
            if latest_link_record is not None and entry_status_value != "REVERSED":
                raise self._conflict(
                    "A reversed reconciliation has a linked journal entry that is not reversed"
                )
            reconciliation_status = "REVERSED"
        elif latest_event_record.event_type == "CONFIRMED":
            if latest_link_record is None:
                reconciliation_status = "CONFIRMED_NOT_LINKED"
            elif entry_status_value == "POSTED":
                reconciliation_status = "LINKED_TO_POSTED_ENTRY"
            elif entry_status_value == "REVERSED":
                reconciliation_status = "LINKED_ENTRY_REVERSED"
            else:
                raise self._conflict(
                    "The latest reconciliation ledger link has an unexpected journal-entry status"
                )
        else:
            raise self._conflict(
                "The latest reconciliation event has an unsupported type"
            )

        link_summary = None
        if latest_link_record is not None:
            link_summary = {
                "id": latest_link_record.id,
                "reconciliation_event_id": latest_link_record.reconciliation_event_id,
                "journal_entry_id": latest_link_record.journal_entry_id,
                "journal_entry_status": entry_status_value,
                "link_sequence": latest_link_record.link_sequence,
                "previous_link_id": latest_link_record.previous_link_id,
                "actor_id": latest_link_record.actor_id,
                "linked_at": latest_link_record.linked_at,
            }

        return {
            "organization_id": organization_id,
            "treasury_bank_account_id": treasury_bank_account_id,
            "bank_transaction_id": transaction.id,
            "transaction_date": transaction.transaction_date,
            "amount": transaction.amount,
            "currency_code": currency_code,
            "external_id": transaction.external_id,
            "reference": transaction.reference,
            "status": reconciliation_status,
            "latest_event": (
                self._serialize(latest_event_record)
                if latest_event_record is not None
                else None
            ),
            "latest_ledger_link": link_summary,
        }

    @staticmethod
    def _encode_worklist_cursor(
        transaction_date: date,
        transaction_id: str,
        *,
        organization_id: str,
        treasury_bank_account_id: str,
        status_filter: str | None,
        start_date: date | None,
        end_date: date | None,
    ) -> str:
        payload = {
            "v": 1,
            "organization": organization_id,
            "account": treasury_bank_account_id,
            "status": status_filter,
            "from": start_date.isoformat() if start_date else None,
            "to": end_date.isoformat() if end_date else None,
            "date": transaction_date.isoformat(),
            "id": transaction_id,
        }
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return base64.urlsafe_b64encode(encoded).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_worklist_cursor(
        cursor: str,
        *,
        organization_id: str,
        treasury_bank_account_id: str,
        status_filter: str | None,
        start_date: date | None,
        end_date: date | None,
    ) -> tuple[date, str]:
        try:
            if not cursor or len(cursor) > 512:
                raise ValueError("Invalid cursor length")
            padded = cursor + ("=" * (-len(cursor) % 4))
            raw = base64.b64decode(padded, altchars=b"-_", validate=True)
            payload = json.loads(raw.decode("utf-8"))
            expected = {
                "v": 1,
                "organization": organization_id,
                "account": treasury_bank_account_id,
                "status": status_filter,
                "from": start_date.isoformat() if start_date else None,
                "to": end_date.isoformat() if end_date else None,
            }
            if not isinstance(payload, dict):
                raise ValueError("Cursor payload must be an object")
            if any(payload.get(key) != value for key, value in expected.items()):
                raise ValueError("Cursor does not match the requested worklist")
            if set(payload) != set(expected) | {"date", "id"}:
                raise ValueError("Unexpected cursor fields")
            if not isinstance(payload["id"], str) or not payload["id"].strip():
                raise ValueError("Invalid transaction identifier")
            return date.fromisoformat(payload["date"]), payload["id"]
        except (
            binascii.Error,
            UnicodeDecodeError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid or incompatible reconciliation worklist cursor",
            ) from exc

    def _reconciliation_status_components(self, organization_id: str):
        latest_event = aliased(BankReconciliationEvent)
        latest_link = aliased(BankReconciliationLedgerLink)
        latest_event_id = (
            select(BankReconciliationEvent.id)
            .where(
                BankReconciliationEvent.organization_id == organization_id,
                BankReconciliationEvent.bank_transaction_id == BankTransaction.id,
            )
            .order_by(desc(BankReconciliationEvent.event_sequence))
            .limit(1)
            .correlate(BankTransaction)
            .scalar_subquery()
        )
        confirmation_event_id = case(
            (latest_event.event_type == "CONFIRMED", latest_event.id),
            (latest_event.event_type == "REVERSED", latest_event.previous_event_id),
            else_=None,
        )
        latest_link_id = (
            select(BankReconciliationLedgerLink.id)
            .where(
                BankReconciliationLedgerLink.organization_id == organization_id,
                BankReconciliationLedgerLink.reconciliation_event_id
                == confirmation_event_id,
            )
            .order_by(desc(BankReconciliationLedgerLink.link_sequence))
            .limit(1)
            .correlate(latest_event)
            .scalar_subquery()
        )
        reconciliation_status = case(
            (
                BankTransaction.amount <= 0,
                case(
                    (latest_event.id.is_(None), "NOT_APPLICABLE"),
                    else_="INTEGRITY_CONFLICT",
                ),
            ),
            (latest_event.id.is_(None), "UNMATCHED"),
            (latest_event.event_type == "PROPOSED", "PROPOSAL_PENDING"),
            (latest_event.event_type == "REJECTED", "REJECTED"),
            (
                latest_event.event_type == "REVERSED",
                case(
                    (latest_link.id.is_(None), "REVERSED"),
                    (JournalEntry.status == JournalEntryStatus.REVERSED, "REVERSED"),
                    else_="INTEGRITY_CONFLICT",
                ),
            ),
            (
                latest_event.event_type == "CONFIRMED",
                case(
                    (latest_link.id.is_(None), "CONFIRMED_NOT_LINKED"),
                    (JournalEntry.status == JournalEntryStatus.POSTED, "LINKED_TO_POSTED_ENTRY"),
                    (JournalEntry.status == JournalEntryStatus.REVERSED, "LINKED_ENTRY_REVERSED"),
                    else_="INTEGRITY_CONFLICT",
                ),
            ),
            else_="INTEGRITY_CONFLICT",
        )

        return (
            latest_event,
            latest_link,
            latest_event_id,
            latest_link_id,
            reconciliation_status,
        )

    async def reconciliation_worklist(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        *,
        status_filter: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> dict:
        """Return a tenant-scoped, keyset-paginated reconciliation queue in one SQL snapshot."""
        allowed_statuses = {
            "NOT_APPLICABLE",
            "UNMATCHED",
            "PROPOSAL_PENDING",
            "REJECTED",
            "CONFIRMED_NOT_LINKED",
            "LINKED_TO_POSTED_ENTRY",
            "LINKED_ENTRY_REVERSED",
            "REVERSED",
            "INTEGRITY_CONFLICT",
        }
        if not 1 <= limit <= 100:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="limit must be between 1 and 100",
            )
        if status_filter is not None and status_filter not in allowed_statuses:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Unsupported reconciliation worklist status",
            )
        if start_date is not None and end_date is not None and start_date > end_date:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="start_date must not be after end_date",
            )

        bank_account = await self.session.scalar(
            select(TreasuryBankAccount.id).where(
                TreasuryBankAccount.organization_id == organization_id,
                TreasuryBankAccount.id == treasury_bank_account_id,
            )
        )
        if bank_account is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Treasury bank account not found",
            )

        cursor_position = None
        if cursor is not None:
            cursor_position = self._decode_worklist_cursor(
                cursor,
                organization_id=organization_id,
                treasury_bank_account_id=treasury_bank_account_id,
                status_filter=status_filter,
                start_date=start_date,
                end_date=end_date,
            )

        (
            latest_event,
            latest_link,
            latest_event_id,
            latest_link_id,
            reconciliation_status,
        ) = self._reconciliation_status_components(organization_id)
        statement = (
            select(
                BankTransaction,
                TreasuryBankAccount.currency_code,
                latest_event,
                latest_link,
                JournalEntry.status,
                reconciliation_status.label("reconciliation_status"),
            )
            .select_from(BankTransaction)
            .join(
                TreasuryBankAccount,
                and_(
                    TreasuryBankAccount.organization_id == BankTransaction.organization_id,
                    TreasuryBankAccount.id == BankTransaction.treasury_bank_account_id,
                ),
            )
            .outerjoin(latest_event, latest_event.id == latest_event_id)
            .outerjoin(latest_link, latest_link.id == latest_link_id)
            .outerjoin(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == latest_link.journal_entry_id,
                ),
            )
            .where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.treasury_bank_account_id == treasury_bank_account_id,
            )
        )
        if start_date is not None:
            statement = statement.where(BankTransaction.transaction_date >= start_date)
        if end_date is not None:
            statement = statement.where(BankTransaction.transaction_date <= end_date)
        if status_filter is not None:
            statement = statement.where(reconciliation_status == status_filter)
        if cursor_position is not None:
            cursor_date, cursor_id = cursor_position
            statement = statement.where(
                or_(
                    BankTransaction.transaction_date < cursor_date,
                    and_(
                        BankTransaction.transaction_date == cursor_date,
                        BankTransaction.id < cursor_id,
                    ),
                )
            )

        rows = (
            await self.session.execute(
                statement.order_by(
                    desc(BankTransaction.transaction_date),
                    desc(BankTransaction.id),
                ).limit(limit + 1)
            )
        ).all()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        items = []
        for (
            transaction,
            currency_code,
            event_record,
            link_record,
            journal_status,
            status_value,
        ) in page_rows:
            journal_status_value = (
                journal_status.value
                if isinstance(journal_status, JournalEntryStatus)
                else (str(journal_status) if journal_status is not None else None)
            )
            if status_value == "INTEGRITY_CONFLICT" and transaction.amount <= 0:
                blockers = ["CUSTOMER_RECONCILIATION_EVENT_ON_BANK_OUTFLOW"]
            elif status_value == "INTEGRITY_CONFLICT":
                blockers = ["LEDGER_LINK_AND_RECONCILIATION_STATE_INCONSISTENT"]
            else:
                blockers = []
            items.append(
                {
                    "bank_transaction_id": transaction.id,
                    "source_import_id": transaction.source_import_id,
                    "transaction_date": transaction.transaction_date,
                    "value_date": transaction.value_date,
                    "amount": transaction.amount,
                    "currency_code": currency_code,
                    "description": transaction.description,
                    "reference": transaction.reference,
                    "external_id": transaction.external_id,
                    "status": status_value,
                    "latest_event_id": event_record.id if event_record else None,
                    "latest_event_type": event_record.event_type if event_record else None,
                    "latest_event_at": event_record.occurred_at if event_record else None,
                    "receipt_id": event_record.receipt_id if event_record else None,
                    "latest_ledger_link_id": link_record.id if link_record else None,
                    "journal_entry_id": link_record.journal_entry_id if link_record else None,
                    "journal_entry_status": journal_status_value,
                    "blockers": blockers,
                }
            )

        next_cursor = None
        if has_more and page_rows:
            last_transaction = page_rows[-1][0]
            next_cursor = self._encode_worklist_cursor(
                last_transaction.transaction_date,
                last_transaction.id,
                organization_id=organization_id,
                treasury_bank_account_id=treasury_bank_account_id,
                status_filter=status_filter,
                start_date=start_date,
                end_date=end_date,
            )

        return {
            "organization_id": organization_id,
            "treasury_bank_account_id": treasury_bank_account_id,
            "limit": limit,
            "item_count": len(items),
            "next_cursor": next_cursor,
            "items": items,
        }

    async def reconciliation_summary(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict:
        """Return account-wide movement and reconciliation totals from one SQL snapshot."""
        if start_date is not None and end_date is not None and start_date > end_date:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="start_date must not be after end_date",
            )

        (
            latest_event,
            latest_link,
            latest_event_id,
            latest_link_id,
            reconciliation_status,
        ) = self._reconciliation_status_components(organization_id)

        transaction_conditions = [
            BankTransaction.organization_id == organization_id,
            BankTransaction.treasury_bank_account_id == treasury_bank_account_id,
        ]
        if start_date is not None:
            transaction_conditions.append(
                BankTransaction.transaction_date >= start_date
            )
        if end_date is not None:
            transaction_conditions.append(
                BankTransaction.transaction_date <= end_date
            )

        statement = (
            select(
                TreasuryBankAccount.currency_code.label("currency_code"),
                reconciliation_status.label("status"),
                func.count(BankTransaction.id).label("transaction_count"),
                func.coalesce(
                    func.sum(BankTransaction.amount),
                    Decimal("0.00"),
                ).label("signed_amount"),
                func.count(
                    case((BankTransaction.amount > 0, BankTransaction.id))
                ).label("inflow_count"),
                func.count(
                    case((BankTransaction.amount < 0, BankTransaction.id))
                ).label("outflow_count"),
                func.coalesce(
                    func.sum(
                        case(
                            (BankTransaction.amount > 0, BankTransaction.amount),
                            else_=Decimal("0.00"),
                        )
                    ),
                    Decimal("0.00"),
                ).label("inflow_amount"),
                func.coalesce(
                    func.sum(
                        case(
                            (BankTransaction.amount < 0, -BankTransaction.amount),
                            else_=Decimal("0.00"),
                        )
                    ),
                    Decimal("0.00"),
                ).label("outflow_amount"),
            )
            .select_from(TreasuryBankAccount)
            .outerjoin(BankTransaction, and_(*transaction_conditions))
            .outerjoin(latest_event, latest_event.id == latest_event_id)
            .outerjoin(latest_link, latest_link.id == latest_link_id)
            .outerjoin(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == latest_link.journal_entry_id,
                ),
            )
            .where(
                TreasuryBankAccount.organization_id == organization_id,
                TreasuryBankAccount.id == treasury_bank_account_id,
            )
            .group_by(TreasuryBankAccount.currency_code, reconciliation_status)
        )
        rows = (await self.session.execute(statement)).all()
        if not rows:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Treasury bank account not found",
            )

        statuses = (
            "NOT_APPLICABLE",
            "UNMATCHED",
            "PROPOSAL_PENDING",
            "REJECTED",
            "CONFIRMED_NOT_LINKED",
            "LINKED_TO_POSTED_ENTRY",
            "LINKED_ENTRY_REVERSED",
            "REVERSED",
            "INTEGRITY_CONFLICT",
        )
        status_totals = {
            status_name: {
                "transaction_count": 0,
                "signed_amount": Decimal("0.00"),
            }
            for status_name in statuses
        }
        transaction_count = 0
        inflow_count = 0
        outflow_count = 0
        inflow_amount = Decimal("0.00")
        outflow_amount = Decimal("0.00")
        net_movement = Decimal("0.00")

        for row in rows:
            status_name = str(row.status)
            signed_amount = Decimal(row.signed_amount or 0)
            status_totals[status_name] = {
                "transaction_count": int(row.transaction_count),
                "signed_amount": signed_amount,
            }
            transaction_count += int(row.transaction_count)
            inflow_count += int(row.inflow_count or 0)
            outflow_count += int(row.outflow_count or 0)
            inflow_amount += Decimal(row.inflow_amount or 0)
            outflow_amount += Decimal(row.outflow_amount or 0)
            net_movement += signed_amount

        return {
            "organization_id": organization_id,
            "treasury_bank_account_id": treasury_bank_account_id,
            "currency_code": rows[0].currency_code,
            "start_date": start_date,
            "end_date": end_date,
            "transaction_count": transaction_count,
            "inflow_count": inflow_count,
            "outflow_count": outflow_count,
            "inflow_amount": inflow_amount,
            "outflow_amount": outflow_amount,
            "net_movement": net_movement,
            "status_totals": [
                {
                    "status": status_name,
                    **status_totals[status_name],
                }
                for status_name in statuses
            ],
        }


    async def reconciliation_portfolio_summary(
        self,
        organization_id: str,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict:
        """Return per-account reconciliation totals without combining currencies."""
        if start_date is not None and end_date is not None and start_date > end_date:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="start_date must not be after end_date",
            )

        (
            latest_event,
            latest_link,
            latest_event_id,
            latest_link_id,
            reconciliation_status,
        ) = self._reconciliation_status_components(organization_id)

        transaction_conditions = [
            BankTransaction.organization_id == organization_id,
            BankTransaction.treasury_bank_account_id == TreasuryBankAccount.id,
        ]
        if start_date is not None:
            transaction_conditions.append(
                BankTransaction.transaction_date >= start_date
            )
        if end_date is not None:
            transaction_conditions.append(
                BankTransaction.transaction_date <= end_date
            )

        statement = (
            select(
                TreasuryBankAccount.id.label("treasury_bank_account_id"),
                TreasuryBankAccount.bank_name.label("bank_name"),
                TreasuryBankAccount.account_name.label("account_name"),
                TreasuryBankAccount.currency_code.label("currency_code"),
                TreasuryBankAccount.is_active.label("is_active"),
                reconciliation_status.label("status"),
                func.count(BankTransaction.id).label("transaction_count"),
                func.coalesce(
                    func.sum(BankTransaction.amount),
                    Decimal("0.00"),
                ).label("signed_amount"),
                func.count(
                    case((BankTransaction.amount > 0, BankTransaction.id))
                ).label("inflow_count"),
                func.count(
                    case((BankTransaction.amount < 0, BankTransaction.id))
                ).label("outflow_count"),
                func.coalesce(
                    func.sum(
                        case(
                            (BankTransaction.amount > 0, BankTransaction.amount),
                            else_=Decimal("0.00"),
                        )
                    ),
                    Decimal("0.00"),
                ).label("inflow_amount"),
                func.coalesce(
                    func.sum(
                        case(
                            (BankTransaction.amount < 0, -BankTransaction.amount),
                            else_=Decimal("0.00"),
                        )
                    ),
                    Decimal("0.00"),
                ).label("outflow_amount"),
            )
            .select_from(TreasuryBankAccount)
            .outerjoin(BankTransaction, and_(*transaction_conditions))
            .outerjoin(latest_event, latest_event.id == latest_event_id)
            .outerjoin(latest_link, latest_link.id == latest_link_id)
            .outerjoin(
                JournalEntry,
                and_(
                    JournalEntry.organization_id == organization_id,
                    JournalEntry.id == latest_link.journal_entry_id,
                ),
            )
            .where(TreasuryBankAccount.organization_id == organization_id)
            .group_by(
                TreasuryBankAccount.id,
                TreasuryBankAccount.bank_name,
                TreasuryBankAccount.account_name,
                TreasuryBankAccount.currency_code,
                TreasuryBankAccount.is_active,
                reconciliation_status,
            )
            .order_by(
                TreasuryBankAccount.bank_name,
                TreasuryBankAccount.account_name,
                TreasuryBankAccount.id,
                reconciliation_status,
            )
        )
        rows = (await self.session.execute(statement)).all()

        statuses = (
            "NOT_APPLICABLE",
            "UNMATCHED",
            "PROPOSAL_PENDING",
            "REJECTED",
            "CONFIRMED_NOT_LINKED",
            "LINKED_TO_POSTED_ENTRY",
            "LINKED_ENTRY_REVERSED",
            "REVERSED",
            "INTEGRITY_CONFLICT",
        )
        accounts: dict[str, dict] = {}
        for row in rows:
            account_id = row.treasury_bank_account_id
            account = accounts.setdefault(
                account_id,
                {
                    "treasury_bank_account_id": account_id,
                    "bank_name": row.bank_name,
                    "account_name": row.account_name,
                    "currency_code": row.currency_code,
                    "is_active": bool(row.is_active),
                    "transaction_count": 0,
                    "inflow_count": 0,
                    "outflow_count": 0,
                    "inflow_amount": Decimal("0.00"),
                    "outflow_amount": Decimal("0.00"),
                    "net_movement": Decimal("0.00"),
                    "status_totals": {
                        status_name: {
                            "transaction_count": 0,
                            "signed_amount": Decimal("0.00"),
                        }
                        for status_name in statuses
                    },
                },
            )
            status_name = str(row.status)
            signed_amount = Decimal(row.signed_amount or 0)
            account["status_totals"][status_name] = {
                "transaction_count": int(row.transaction_count),
                "signed_amount": signed_amount,
            }
            account["transaction_count"] += int(row.transaction_count)
            account["inflow_count"] += int(row.inflow_count or 0)
            account["outflow_count"] += int(row.outflow_count or 0)
            account["inflow_amount"] += Decimal(row.inflow_amount or 0)
            account["outflow_amount"] += Decimal(row.outflow_amount or 0)
            account["net_movement"] += signed_amount

        account_rows = []
        for account in accounts.values():
            account["status_totals"] = [
                {
                    "status": status_name,
                    **account["status_totals"][status_name],
                }
                for status_name in statuses
            ]
            account_rows.append(account)

        return {
            "organization_id": organization_id,
            "start_date": start_date,
            "end_date": end_date,
            "account_count": len(account_rows),
            "accounts": account_rows,
        }
