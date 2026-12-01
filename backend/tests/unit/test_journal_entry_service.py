from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.models import Account, FiscalPeriod, Organization
from app.models.audit.audit_log import AuditLog
from app.models.accounting.journal_entry import JournalEntry, JournalEntryStatus
from app.models.accounting.ledger_posting import LedgerPosting
from app.core.enums.accounting import FiscalPeriodStatus
from app.schemas.accounting.journal_entry import (
    JournalEntryCreate,
    JournalEntryLineCreate,
    JournalEntryReverse,
    JournalEntryReversalDecision,
)
from app.services.accounting.journal_entry_service import JournalEntryService


@pytest.mark.asyncio
async def test_create_and_post_journal_entry_persists_audit_events(db_session):
    organization_id = "org-1"
    db_session.add(Organization(id=organization_id, name="org-1"))
    period = FiscalPeriod(id="period-1", organization_id=organization_id, fiscal_year_id="year-1", name="January 2026", start_date=date(2026, 1, 1), end_date=date(2026, 1, 31), status=FiscalPeriodStatus.OPEN)
    debit_account = Account(id="account-1", organization_id=organization_id, code="601", name="Purchases", account_type="EXPENSE")
    credit_account = Account(id="account-2", organization_id=organization_id, code="401", name="Suppliers", account_type="LIABILITY")
    db_session.add_all([period, debit_account, credit_account])
    await db_session.commit()
    data = JournalEntryCreate(fiscal_period_id=period.id, entry_date=date(2026, 1, 15), description="Supplier invoice", idempotency_key="invoice-2026-0001", lines=[JournalEntryLineCreate(account_id=debit_account.id, debit=Decimal("100.00")), JournalEntryLineCreate(account_id=credit_account.id, credit=Decimal("100.00"))])
    service = JournalEntryService(db_session)
    entry = await service.create(organization_id, "creator-1", data)
    assert entry.status == JournalEntryStatus.DRAFT
    assert entry.created_by == "creator-1"
    assert len(entry.lines) == 2

    created_audit = await db_session.scalar(
        select(AuditLog).where(
            AuditLog.organization_id == organization_id,
            AuditLog.entity_type == "journal_entry",
            AuditLog.entity_id == entry.id,
            AuditLog.action == "JOURNAL_ENTRY_CREATED",
        )
    )
    assert created_audit is not None
    assert created_audit.actor_id == "creator-1"
    assert created_audit.sequence_no == 1
    assert created_audit.previous_hash is None
    assert created_audit.record_hash

    posted = await service.post(organization_id, entry.id, "user-1")
    assert posted.status == JournalEntryStatus.POSTED
    assert posted.posted_by == "user-1"
    assert posted.posted_at is not None
    postings = list(await db_session.scalars(select(LedgerPosting).where(LedgerPosting.journal_entry_id == entry.id)))
    assert len(postings) == 2
    assert sum((Decimal(p.debit) for p in postings), Decimal("0")) == Decimal("100.00")
    assert sum((Decimal(p.credit) for p in postings), Decimal("0")) == Decimal("100.00")

    audit_rows = list(
        await db_session.scalars(
            select(AuditLog)
            .where(AuditLog.organization_id == organization_id)
            .order_by(AuditLog.sequence_no)
        )
    )
    assert [row.action for row in audit_rows] == ["JOURNAL_ENTRY_CREATED", "JOURNAL_ENTRY_POSTED"]
    assert audit_rows[1].previous_hash == audit_rows[0].record_hash


@pytest.mark.asyncio
async def test_journal_creator_cannot_post_same_entry(db_session):
    organization_id = "org-segregation-post"
    db_session.add(Organization(id=organization_id, name=organization_id))
    period = FiscalPeriod(id="period-segregation-post", organization_id=organization_id, fiscal_year_id="year-segregation-post", name="May 2026", start_date=date(2026, 5, 1), end_date=date(2026, 5, 31), status=FiscalPeriodStatus.OPEN)
    debit = Account(id="account-segregation-post-debit", organization_id=organization_id, code="605", name="Expense", account_type="EXPENSE")
    credit = Account(id="account-segregation-post-credit", organization_id=organization_id, code="405", name="Payable", account_type="LIABILITY")
    db_session.add_all([period, debit, credit])
    await db_session.commit()
    service = JournalEntryService(db_session)
    entry = await service.create(
        organization_id,
        "creator-1",
        JournalEntryCreate(
            fiscal_period_id=period.id,
            entry_date=date(2026, 5, 12),
            description="Segregation proof",
            idempotency_key="segregation-post-1",
            lines=[
                JournalEntryLineCreate(account_id=debit.id, debit=Decimal("80.00")),
                JournalEntryLineCreate(account_id=credit.id, credit=Decimal("80.00")),
            ],
        ),
    )
    entry_id = entry.id

    with pytest.raises(HTTPException) as exc_info:
        await service.post(organization_id, entry_id, "creator-1")
    assert exc_info.value.status_code == 403

    persisted = await db_session.scalar(select(JournalEntry).where(JournalEntry.id == entry_id))
    assert persisted.status == JournalEntryStatus.DRAFT
    assert persisted.created_by == "creator-1"
    assert persisted.posted_by is None
    assert await db_session.scalar(select(func.count(LedgerPosting.id)).where(LedgerPosting.journal_entry_id == entry_id)) == 0


@pytest.mark.asyncio
async def test_create_idempotency_retry_does_not_duplicate_audit(db_session):
    organization_id = "org-idempotent"
    db_session.add(Organization(id=organization_id, name="org-idempotent"))
    period = FiscalPeriod(id="period-idempotent", organization_id=organization_id, fiscal_year_id="year-idempotent", name="April 2026", start_date=date(2026, 4, 1), end_date=date(2026, 4, 30), status=FiscalPeriodStatus.OPEN)
    a1 = Account(id="account-idempotent-1", organization_id=organization_id, code="604", name="Expense", account_type="EXPENSE")
    a2 = Account(id="account-idempotent-2", organization_id=organization_id, code="404", name="Payable", account_type="LIABILITY")
    db_session.add_all([period, a1, a2])
    await db_session.commit()
    service = JournalEntryService(db_session)
    data = JournalEntryCreate(fiscal_period_id=period.id, entry_date=date(2026, 4, 10), description="Invoice", idempotency_key="same-create-key", lines=[JournalEntryLineCreate(account_id=a1.id, debit=Decimal("75.00")), JournalEntryLineCreate(account_id=a2.id, credit=Decimal("75.00"))])

    first = await service.create(organization_id, "creator-1", data)
    retry = await service.create(organization_id, "creator-2", data)

    assert retry.id == first.id
    assert retry.created_by == "creator-1"
    audit_count = await db_session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.organization_id == organization_id,
            AuditLog.entity_id == first.id,
            AuditLog.action == "JOURNAL_ENTRY_CREATED",
        )
    )
    assert audit_count == 1


@pytest.mark.asyncio
async def test_idempotency_rejects_changed_payload(db_session):
    organization_id = "org-2"
    period = FiscalPeriod(id="period-2", organization_id=organization_id, fiscal_year_id="year-2", name="February 2026", start_date=date(2026, 2, 1), end_date=date(2026, 2, 28), status=FiscalPeriodStatus.OPEN)
    a1 = Account(id="account-3", organization_id=organization_id, code="602", name="Purchases 2", account_type="EXPENSE")
    a2 = Account(id="account-4", organization_id=organization_id, code="402", name="Suppliers 2", account_type="LIABILITY")
    db_session.add_all([Organization(id=organization_id, name="org-2"), period, a1, a2])
    await db_session.commit()
    service = JournalEntryService(db_session)
    first = JournalEntryCreate(fiscal_period_id=period.id, entry_date=date(2026, 2, 10), description="Invoice A", idempotency_key="same-key", lines=[JournalEntryLineCreate(account_id=a1.id, debit=Decimal("50.00")), JournalEntryLineCreate(account_id=a2.id, credit=Decimal("50.00"))])
    await service.create(organization_id, "creator-1", first)
    changed = first.model_copy(update={"description": "Invoice B"})
    with pytest.raises(HTTPException) as exc_info:
        await service.create(organization_id, "creator-1", changed)
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_posted_entry_requires_maker_checker_reversal_and_is_audited(db_session):
    organization_id = "org-reversal"
    db_session.add(Organization(id=organization_id, name="org-reversal"))
    period = FiscalPeriod(
        id="period-reversal",
        organization_id=organization_id,
        fiscal_year_id="year-reversal",
        name="March 2026",
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 31),
        status=FiscalPeriodStatus.OPEN,
    )
    debit_account = Account(
        id="account-reversal-1",
        organization_id=organization_id,
        code="603",
        name="Expense",
        account_type="EXPENSE",
    )
    credit_account = Account(
        id="account-reversal-2",
        organization_id=organization_id,
        code="403",
        name="Payable",
        account_type="LIABILITY",
    )
    db_session.add_all([period, debit_account, credit_account])
    await db_session.commit()

    service = JournalEntryService(db_session)
    entry = await service.create(
        organization_id,
        "creator-1",
        JournalEntryCreate(
            fiscal_period_id=period.id,
            entry_date=date(2026, 3, 10),
            description="Original",
            idempotency_key="original-1",
            lines=[
                JournalEntryLineCreate(account_id=debit_account.id, debit=Decimal("125.00")),
                JournalEntryLineCreate(account_id=credit_account.id, credit=Decimal("125.00")),
            ],
        ),
    )
    await service.post(organization_id, entry.id, "poster-1")

    with pytest.raises(HTTPException) as exc_info:
        await service.request_reversal(organization_id, entry.id, "creator-1", "Creator self-request")
    assert exc_info.value.status_code == 403

    request = await service.request_reversal(
        organization_id, entry.id, "requester-1", "Original entry requires correction"
    )
    request_retry = await service.request_reversal(
        organization_id, entry.id, "requester-1", "Original entry requires correction"
    )
    assert request_retry.id == request.id
    assert request.event_type == "REVERSAL_REQUESTED"

    decision = JournalEntryReversalDecision(
        approve=True,
        reason="Independent approval",
        reversal=JournalEntryReverse(
            idempotency_key="reversal-1",
            description="Approved correction",
        ),
    )
    with pytest.raises(HTTPException) as exc_info:
        await service.decide_reversal(
            organization_id, entry.id, request.request_id, "requester-1", decision
        )
    assert exc_info.value.status_code == 403

    result = await service.decide_reversal(
        organization_id, entry.id, request.request_id, "manager-1", decision
    )
    reversal = result["reversal"]
    assert result["event"].event_type == "REVERSAL_APPROVED"
    assert reversal.status == JournalEntryStatus.POSTED
    assert reversal.reversal_of_id == entry.id
    assert reversal.created_by == "manager-1"
    assert reversal.posted_by == "manager-1"
    assert len(reversal.lines) == 2
    assert sum((Decimal(line.debit) for line in reversal.lines), Decimal("0.00")) == Decimal("125.00")
    assert sum((Decimal(line.credit) for line in reversal.lines), Decimal("0.00")) == Decimal("125.00")

    retry = await service.decide_reversal(
        organization_id, entry.id, request.request_id, "manager-1", decision
    )
    assert retry["reversal"].id == reversal.id

    changed_decision = decision.model_copy(
        update={
            "reversal": decision.reversal.model_copy(
                update={"description": "Changed after approval"}
            )
        }
    )
    with pytest.raises(HTTPException) as exc_info:
        await service.decide_reversal(
            organization_id, entry.id, request.request_id, "manager-1", changed_decision
        )
    assert exc_info.value.status_code == 409

    original = await db_session.scalar(select(JournalEntry).where(JournalEntry.id == entry.id))
    assert original.status == JournalEntryStatus.REVERSED
    reversal_postings = list(
        await db_session.scalars(
            select(LedgerPosting).where(LedgerPosting.journal_entry_id == reversal.id)
        )
    )
    assert len(reversal_postings) == 2

    from app.services.accounting.ledger_service import LedgerService

    reconciliation = await LedgerService(db_session).reconcile_postings(
        organization_id,
        fiscal_period_id=period.id,
        start_date=period.start_date,
        end_date=period.end_date,
    )
    assert reconciliation["is_reconciled"] is True
    assert reconciliation["expected_journal_lines"] == 4
    assert reconciliation["actual_ledger_postings"] == 4

    lifecycle = await service.get_reversal_lifecycle(organization_id, entry.id)
    assert lifecycle["lifecycle_status"] == "COMPLETED"
    assert lifecycle["reversal_journal_entry_id"] == reversal.id
    assert [event.event_type for event in lifecycle["events"]] == [
        "REVERSAL_REQUESTED",
        "REVERSAL_APPROVED",
    ]

    audit_rows = list(
        await db_session.scalars(
            select(AuditLog)
            .where(AuditLog.organization_id == organization_id)
            .order_by(AuditLog.sequence_no)
        )
    )
    assert [row.action for row in audit_rows] == [
        "JOURNAL_ENTRY_CREATED",
        "JOURNAL_ENTRY_POSTED",
        "JOURNAL_ENTRY_REVERSAL_REQUESTED",
        "JOURNAL_ENTRY_REVERSAL_APPROVED",
        "JOURNAL_ENTRY_REVERSED",
    ]
    for previous, current in zip(audit_rows, audit_rows[1:]):
        assert current.previous_hash == previous.record_hash


@pytest.mark.asyncio
async def test_post_idempotency_retry_does_not_duplicate_posting_audit(db_session):
    organization_id = "org-post-idempotency"
    db_session.add(Organization(id=organization_id, name=organization_id))
    period = FiscalPeriod(
        id="period-post-idempotency",
        organization_id=organization_id,
        fiscal_year_id="year-post-idempotency",
        name="November 2026",
        start_date=date(2026, 11, 1),
        end_date=date(2026, 11, 30),
        status=FiscalPeriodStatus.OPEN,
    )
    debit = Account(
        id="account-post-idempotency-debit",
        organization_id=organization_id,
        code="606",
        name="Expense",
        account_type="EXPENSE",
    )
    credit = Account(
        id="account-post-idempotency-credit",
        organization_id=organization_id,
        code="406",
        name="Payable",
        account_type="LIABILITY",
    )
    db_session.add_all([period, debit, credit])
    await db_session.commit()

    service = JournalEntryService(db_session)
    entry = await service.create(
        organization_id,
        "creator-post-idempotency",
        JournalEntryCreate(
            fiscal_period_id=period.id,
            entry_date=date(2026, 11, 15),
            description="Posting retry idempotency",
            idempotency_key="posting-retry-idempotency",
            lines=[
                JournalEntryLineCreate(account_id=debit.id, debit=Decimal("90.00")),
                JournalEntryLineCreate(account_id=credit.id, credit=Decimal("90.00")),
            ],
        ),
    )

    first = await service.post(organization_id, entry.id, "poster-first")
    retry = await service.post(organization_id, entry.id, "poster-retry")

    assert first.status == JournalEntryStatus.POSTED
    assert retry.status == JournalEntryStatus.POSTED
    assert retry.posted_by == "poster-first"
    assert await db_session.scalar(
        select(func.count(LedgerPosting.id)).where(LedgerPosting.journal_entry_id == entry.id)
    ) == 2
    assert await db_session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.organization_id == organization_id,
            AuditLog.entity_type == "journal_entry",
            AuditLog.entity_id == entry.id,
            AuditLog.action == "JOURNAL_ENTRY_POSTED",
        )
    ) == 1


@pytest.mark.asyncio
async def test_reversal_idempotency_key_is_bound_to_original_journal(db_session):
    organization_id = "org-reversal-idempotency-binding"
    db_session.add(Organization(id=organization_id, name=organization_id))
    period = FiscalPeriod(
        id="period-reversal-idempotency-binding",
        organization_id=organization_id,
        fiscal_year_id="year-reversal-idempotency-binding",
        name="June 2026",
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 30),
        status=FiscalPeriodStatus.OPEN,
    )
    debit = Account(
        id="account-reversal-idempotency-debit",
        organization_id=organization_id,
        code="607",
        name="Expense",
        account_type="EXPENSE",
    )
    credit = Account(
        id="account-reversal-idempotency-credit",
        organization_id=organization_id,
        code="407",
        name="Payable",
        account_type="LIABILITY",
    )
    db_session.add_all([period, debit, credit])
    await db_session.commit()

    service = JournalEntryService(db_session)

    async def create_and_post(key: str, description: str) -> JournalEntry:
        entry = await service.create(
            organization_id,
            "journal-creator",
            JournalEntryCreate(
                fiscal_period_id=period.id,
                entry_date=date(2026, 6, 15),
                description=description,
                idempotency_key=key,
                lines=[
                    JournalEntryLineCreate(account_id=debit.id, debit=Decimal("64.00")),
                    JournalEntryLineCreate(account_id=credit.id, credit=Decimal("64.00")),
                ],
            ),
        )
        return await service.post(organization_id, entry.id, "journal-poster")

    first = await create_and_post("reversal-source-first", "First posted source")
    second = await create_and_post("reversal-source-second", "Second posted source")
    first_id = first.id
    second_id = second.id
    shared_reversal = JournalEntryReverse(
        idempotency_key="shared-reversal-idempotency-key",
        description="Controlled correction",
    )
    first_request = await service.request_reversal(
        organization_id, first_id, "reversal-requester", "Correct first source"
    )
    first_decision = await service.decide_reversal(
        organization_id,
        first_id,
        first_request.request_id,
        "reversal-manager",
        JournalEntryReversalDecision(
            approve=True,
            reason="Approve first source correction",
            reversal=shared_reversal,
        ),
    )
    assert first_decision["reversal"].reversal_of_id == first_id

    second_request = await service.request_reversal(
        organization_id, second_id, "reversal-requester", "Correct second source"
    )
    with pytest.raises(HTTPException) as exc_info:
        await service.decide_reversal(
            organization_id,
            second_id,
            second_request.request_id,
            "reversal-manager",
            JournalEntryReversalDecision(
                approve=True,
                reason="Approve second source correction",
                reversal=shared_reversal,
            ),
        )
    assert exc_info.value.status_code == 409

    persisted_second = await db_session.scalar(
        select(JournalEntry).where(
            JournalEntry.organization_id == organization_id,
            JournalEntry.id == second_id,
        )
    )
    assert persisted_second.status == JournalEntryStatus.POSTED
    assert await db_session.scalar(
        select(func.count(JournalEntry.id)).where(
            JournalEntry.organization_id == organization_id,
            JournalEntry.reversal_of_id == first_id,
        )
    ) == 1
    assert await db_session.scalar(
        select(func.count(JournalEntry.id)).where(
            JournalEntry.organization_id == organization_id,
            JournalEntry.reversal_of_id == second_id,
        )
    ) == 0
    assert await db_session.scalar(
        select(func.count(AuditLog.id)).where(
            AuditLog.organization_id == organization_id,
            AuditLog.action == "JOURNAL_ENTRY_REVERSED",
        )
    ) == 1



@pytest.mark.asyncio
async def test_rejected_reversal_can_be_resubmitted_without_mutating_original(db_session):
    organization_id = "org-reversal-rejected"
    db_session.add(Organization(id=organization_id, name=organization_id))
    period = FiscalPeriod(
        id="period-reversal-rejected",
        organization_id=organization_id,
        fiscal_year_id="year-reversal-rejected",
        name="July 2026",
        start_date=date(2026, 7, 1),
        end_date=date(2026, 7, 31),
        status=FiscalPeriodStatus.OPEN,
    )
    debit = Account(
        id="account-reversal-rejected-debit",
        organization_id=organization_id,
        code="608",
        name="Expense",
        account_type="EXPENSE",
    )
    credit = Account(
        id="account-reversal-rejected-credit",
        organization_id=organization_id,
        code="408",
        name="Payable",
        account_type="LIABILITY",
    )
    db_session.add_all([period, debit, credit])
    await db_session.commit()

    service = JournalEntryService(db_session)
    entry = await service.create(
        organization_id,
        "reversal-rejected-creator",
        JournalEntryCreate(
            fiscal_period_id=period.id,
            entry_date=date(2026, 7, 10),
            description="Source journal for rejection test",
            idempotency_key="reversal-rejected-source",
            lines=[
                JournalEntryLineCreate(account_id=debit.id, debit=Decimal("45.00")),
                JournalEntryLineCreate(account_id=credit.id, credit=Decimal("45.00")),
            ],
        ),
    )
    await service.post(organization_id, entry.id, "reversal-rejected-poster")

    first_request = await service.request_reversal(
        organization_id, entry.id, "reversal-rejected-requester", "First correction request"
    )
    rejected = await service.decide_reversal(
        organization_id,
        entry.id,
        first_request.request_id,
        "reversal-rejected-manager",
        JournalEntryReversalDecision(
            approve=False,
            reason="Evidence is insufficient",
        ),
    )
    assert rejected["event"].event_type == "REVERSAL_REJECTED"
    assert rejected["reversal"] is None

    original = await db_session.scalar(
        select(JournalEntry).where(JournalEntry.organization_id == organization_id, JournalEntry.id == entry.id)
    )
    assert original.status == JournalEntryStatus.POSTED
    assert await db_session.scalar(
        select(func.count(JournalEntry.id)).where(
            JournalEntry.organization_id == organization_id,
            JournalEntry.reversal_of_id == entry.id,
        )
    ) == 0

    second_request = await service.request_reversal(
        organization_id, entry.id, "reversal-rejected-requester-2", "Updated correction request"
    )
    assert second_request.request_id != first_request.request_id
    assert second_request.sequence_number == 3
    lifecycle = await service.get_reversal_lifecycle(organization_id, entry.id)
    assert lifecycle["lifecycle_status"] == "PENDING"
    assert [event.event_type for event in lifecycle["events"]] == [
        "REVERSAL_REQUESTED",
        "REVERSAL_REJECTED",
        "REVERSAL_REQUESTED",
    ]
