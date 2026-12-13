import base64
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import app.models  # noqa: F401 - register all mapped tables
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.organization import Organization
from app.models.supplier import Supplier
from app.models.supplier_invoice import SupplierInvoice, SupplierInvoiceStatus
from app.models.supplier_payment import (
    SupplierPayment,
    SupplierPaymentAllocation,
    SupplierPaymentMethod,
    SupplierPaymentReversal,
)
from app.models.user import User
from app.models.audit.audit_log import AuditLog
from app.schemas.supplier_payment import (
    SupplierPaymentAllocationCreate,
    SupplierPaymentCreate,
    SupplierPaymentReverse,
    SupplierPaymentResponse,
    SupplierPaymentWorklistItem,
    SupplierPaymentWorklistStatus,
)
from app.services.supplier_invoice_service import SupplierInvoiceService
from app.services.supplier_payment_service import SupplierPaymentService


def test_latest_reconciliation_event_aggregate_is_tenant_scoped():
    latest = SupplierPaymentService._latest_reconciliation_events("organization-1")
    statement = latest.element
    grouped_columns = tuple(column.key for column in statement._group_by_clauses)
    tenant_predicate = statement.whereclause

    # Assert the SQLAlchemy expression contract directly: a broad substring
    # check could pass even if organization_id disappeared from GROUP BY.
    assert tuple(latest.c.keys()) == (
        "organization_id",
        "bank_transaction_id",
        "event_sequence",
    )
    assert grouped_columns == ("organization_id", "bank_transaction_id")
    assert tenant_predicate.left.key == "organization_id"
    assert tenant_predicate.right.value == "organization-1"


@pytest.mark.asyncio
async def test_record_payment_rechecks_idempotency_after_supplier_lock():
    payment_date = date(2026, 11, 29)
    data = SupplierPaymentCreate(
        supplier_id="supplier-1",
        payment_reference="BANK-REF-001",
        payment_date=payment_date,
        currency_code="XAF",
        amount=Decimal("125.50"),
        payment_method=SupplierPaymentMethod.BANK_TRANSFER,
    )
    existing = SimpleNamespace(
        id="existing-payment",
        supplier_id=data.supplier_id,
        payment_reference=data.payment_reference,
        payment_date=data.payment_date,
        currency_code=data.currency_code,
        amount=data.amount,
        payment_method=data.payment_method.value,
        notes=data.notes,
    )
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=[None, None, existing]),
        add=Mock(),
    )
    service = SupplierPaymentService(session)
    service.supplier_repository.get_for_update = AsyncMock(
        return_value=SimpleNamespace(is_active=False)
    )
    service._payment_response = AsyncMock(
        return_value={"id": existing.id, "status": "UNAPPLIED"}
    )

    result = await service.record_payment(
        "organization-1", "actor-1", data, "payment-idempotency-key"
    )

    assert result["id"] == existing.id
    assert session.scalar.await_count == 3
    service.supplier_repository.get_for_update.assert_awaited_once_with(
        "organization-1", data.supplier_id
    )
    service._payment_response.assert_awaited_once_with(
        "organization-1", existing.id
    )
    session.add.assert_not_called()


@pytest.mark.asyncio
async def test_supplier_payment_allocation_reversal_and_net_ap_exposure(db_session):
    now = datetime.now(timezone.utc)
    organization = Organization(id="payment-org", name="Payment Org", is_active=True)
    creator = User(id="payment-creator", email="payment-creator@example.test", hashed_password="not-a-real-password-hash", is_active=True, is_superuser=False)
    approver = User(id="payment-approver", email="payment-approver@example.test", hashed_password="not-a-real-password-hash", is_active=True, is_superuser=False)
    manager = User(id="payment-manager", email="payment-manager@example.test", hashed_password="not-a-real-password-hash", is_active=True, is_superuser=False)
    supplier = Supplier(
        id="payment-supplier", organization_id=organization.id, code="SUP-PAY",
        legal_name="Payment test supplier", is_active=True,
        created_by=creator.id, updated_by=creator.id,
    )
    invoices = [
        SupplierInvoice(
            id="payment-invoice-1", organization_id=organization.id, supplier_id=supplier.id,
            invoice_number="PAY-INV-001", invoice_date=date(2026, 11, 1),
            due_date=date(2026, 11, 30), currency_code="XAF",
            subtotal=Decimal("80.00"), tax_amount=Decimal("0.00"), total_amount=Decimal("80.00"),
            status=SupplierInvoiceStatus.APPROVED, created_by=creator.id,
            updated_by=approver.id, approved_by=approver.id, approved_at=now,
        ),
        SupplierInvoice(
            id="payment-invoice-2", organization_id=organization.id, supplier_id=supplier.id,
            invoice_number="PAY-INV-002", invoice_date=date(2026, 11, 2),
            due_date=date(2026, 12, 1), currency_code="XAF",
            subtotal=Decimal("60.00"), tax_amount=Decimal("0.00"), total_amount=Decimal("60.00"),
            status=SupplierInvoiceStatus.APPROVED, created_by=creator.id,
            updated_by=approver.id, approved_by=approver.id, approved_at=now,
        ),
    ]
    db_session.add_all([organization, creator, approver, manager, supplier, *invoices])
    await db_session.commit()

    payments = SupplierPaymentService(db_session)
    payment_data = SupplierPaymentCreate(
        supplier_id=supplier.id, payment_reference="BANK-REF-001",
        payment_date=date(2026, 11, 20), currency_code="XAF",
        amount=Decimal("100.00"), payment_method=SupplierPaymentMethod.BANK_TRANSFER,
    )
    payment = await payments.record_payment(organization.id, creator.id, payment_data, "payment-create-key")
    replay = await payments.record_payment(organization.id, creator.id, payment_data, "payment-create-key")
    assert replay["id"] == payment["id"]
    assert payment["status"] == "UNAPPLIED"
    assert payment["supplier_code"] == "SUP-PAY"
    assert payment["supplier_name"] == "Payment test supplier"
    assert payment["supplier_identity_source"] == "PAYMENT_SNAPSHOT"

    # A later supplier-master edit must not rewrite the identity captured
    # on the immutable payment record.
    supplier.code = "SUP-PAY-RENAMED"
    supplier.legal_name = "Renamed payment supplier"
    await db_session.commit()
    payment = await payments.get(organization.id, payment["id"])
    assert payment["supplier_code"] == "SUP-PAY"
    assert payment["supplier_name"] == "Payment test supplier"
    assert payment["supplier_identity_source"] == "PAYMENT_SNAPSHOT"
    snapshot_worklist = await payments.list_payments(organization.id)
    assert snapshot_worklist["items"][0]["supplier_code"] == "SUP-PAY"
    assert snapshot_worklist["items"][0]["supplier_name"] == "Payment test supplier"
    assert snapshot_worklist["items"][0]["supplier_identity_source"] == "PAYMENT_SNAPSHOT"

    with pytest.raises(HTTPException) as reused_key:
        await payments.record_payment(
            organization.id, creator.id,
            payment_data.model_copy(update={"amount": Decimal("101.00")}),
            "payment-create-key",
        )
    assert reused_key.value.status_code == 409

    first_data = SupplierPaymentAllocationCreate(invoice_id=invoices[0].id, amount=Decimal("70.00"))
    first = await payments.allocate(organization.id, creator.id, payment["id"], first_data, "payment-allocation-1")
    first_replay = await payments.allocate(organization.id, creator.id, payment["id"], first_data, "payment-allocation-1")
    assert first_replay.id == first.id

    second = await payments.allocate(
        organization.id, creator.id, payment["id"],
        SupplierPaymentAllocationCreate(invoice_id=invoices[1].id, amount=Decimal("30.00")),
        "payment-allocation-2",
    )
    assert second.payment_id == payment["id"]

    with pytest.raises(HTTPException) as over_payment:
        await payments.allocate(
            organization.id, creator.id, payment["id"],
            SupplierPaymentAllocationCreate(invoice_id=invoices[1].id, amount=Decimal("1.00")),
            "payment-allocation-3",
        )
    assert over_payment.value.status_code == 422

    with pytest.raises(HTTPException) as reused_allocation_key:
        await payments.allocate(
            organization.id, creator.id, payment["id"],
            SupplierPaymentAllocationCreate(invoice_id=invoices[1].id, amount=Decimal("29.00")),
            "payment-allocation-2",
        )
    assert reused_allocation_key.value.status_code == 409

    summary = await payments.get(organization.id, payment["id"])
    assert summary["status"] == "FULLY_ALLOCATED"
    assert summary["allocated_amount"] == Decimal("100.00")
    assert summary["unapplied_amount"] == Decimal("0.00")
    assert summary["allocation_count"] == 2
    assert summary["reversal_id"] is None
    assert summary["reversal_reason"] is None
    assert summary["reversed_by"] is None

    invoice_service = SupplierInvoiceService(db_session)
    aging = await invoice_service.approved_exposure_aging(organization.id, date(2026, 11, 29))
    assert aging[0]["total_amount"] == Decimal("40.00")

    with pytest.raises(HTTPException) as cancel_active:
        await invoice_service.cancel(organization.id, invoices[0].id, manager.id)
    assert cancel_active.value.status_code == 409

    with pytest.raises(HTTPException) as self_reverse:
        await payments.reverse(
            organization.id,
            creator.id,
            payment["id"],
            SupplierPaymentReverse(reason="duplicate"),
            "self-reversal-key",
        )
    assert self_reverse.value.status_code == 403

    reversal_data = SupplierPaymentReverse(reason="Duplicate bank instruction")
    reversed_payment = await payments.reverse(
        organization.id, manager.id, payment["id"], reversal_data, "payment-reversal-key"
    )
    assert reversed_payment["status"] == "REVERSED"
    assert reversed_payment["allocated_amount"] == Decimal("0.00")
    assert reversed_payment["allocation_count"] == 0
    assert reversed_payment["active_allocated_amount"] == Decimal("0.00")
    assert reversed_payment["active_allocation_count"] == 0
    assert reversed_payment["historical_allocated_amount"] == Decimal("100.00")
    assert reversed_payment["historical_allocation_count"] == 2
    assert reversed_payment["reversal_id"] is not None
    assert reversed_payment["reversal_reason"] == "Duplicate bank instruction"
    assert reversed_payment["reversed_by"] == manager.id
    reversal_response = SupplierPaymentResponse.model_validate(reversed_payment)
    assert reversal_response.reversal_reason == "Duplicate bank instruction"

    reversal_replay = await payments.reverse(
        organization.id, manager.id, payment["id"], reversal_data, "payment-reversal-key"
    )
    assert reversal_replay["id"] == reversed_payment["id"]
    assert reversal_replay["status"] == "REVERSED"
    assert reversal_replay["reversal_id"] == reversed_payment["reversal_id"]
    assert reversal_replay["reversal_reason"] == reversed_payment["reversal_reason"]
    assert reversal_replay["reversed_by"] == reversed_payment["reversed_by"]

    with pytest.raises(HTTPException) as changed_payload:
        await payments.reverse(
            organization.id,
            manager.id,
            payment["id"],
            SupplierPaymentReverse(reason="Different reason"),
            "payment-reversal-key",
        )
    assert changed_payload.value.status_code == 409

    with pytest.raises(HTTPException) as second_reversal:
        await payments.reverse(
            organization.id, manager.id, payment["id"], reversal_data, "different-reversal-key"
        )
    assert second_reversal.value.status_code == 409

    with pytest.raises(HTTPException) as blank_key:
        await payments.reverse(organization.id, manager.id, payment["id"], reversal_data, "   ")
    assert blank_key.value.status_code == 422

    restored_aging = await invoice_service.approved_exposure_aging(organization.id, date(2026, 11, 29))
    assert restored_aging[0]["total_amount"] == Decimal("140.00")

    cancelled = await invoice_service.cancel(organization.id, invoices[0].id, manager.id)
    assert cancelled.status == SupplierInvoiceStatus.CANCELLED
    audit_rows = (
        await db_session.scalars(
            select(AuditLog)
            .where(AuditLog.organization_id == organization.id)
            .order_by(AuditLog.sequence_no)
        )
    ).all()
    assert len(audit_rows) == 5
    assert [row.sequence_no for row in audit_rows] == [1, 2, 3, 4, 5]
    assert [row.action for row in audit_rows[:4]] == [
        "SUPPLIER_PAYMENT_RECORDED",
        "SUPPLIER_PAYMENT_ALLOCATED",
        "SUPPLIER_PAYMENT_ALLOCATED",
        "SUPPLIER_PAYMENT_REVERSED",
    ]
    assert audit_rows[0].previous_hash is None
    assert all(
        audit_rows[index].previous_hash == audit_rows[index - 1].record_hash
        for index in range(1, len(audit_rows))
    )



@pytest.mark.asyncio
async def test_supplier_payment_worklist_is_tenant_scoped_keyset_paginated_and_read_only(db_session):
    now = datetime.now(timezone.utc)
    organization = Organization(id="worklist-org", name="Worklist Org", is_active=True)
    other_organization = Organization(id="worklist-other-org", name="Other Worklist Org", is_active=True)
    creator = User(
        id="worklist-creator",
        email="worklist-creator@example.test",
        hashed_password="not-a-real-password-hash",
        is_active=True,
        is_superuser=False,
    )
    manager = User(
        id="worklist-manager",
        email="worklist-manager@example.test",
        hashed_password="not-a-real-password-hash",
        is_active=True,
        is_superuser=False,
    )
    other_creator = User(
        id="worklist-other-creator",
        email="worklist-other-creator@example.test",
        hashed_password="not-a-real-password-hash",
        is_active=True,
        is_superuser=False,
    )
    supplier = Supplier(
        id="worklist-supplier",
        organization_id=organization.id,
        code="WORKLIST-SUP",
        legal_name="Worklist supplier",
        is_active=True,
        created_by=creator.id,
        updated_by=creator.id,
    )
    other_supplier = Supplier(
        id="worklist-other-supplier",
        organization_id=other_organization.id,
        code="OTHER-WORKLIST-SUP",
        legal_name="Other tenant supplier",
        is_active=True,
        created_by=other_creator.id,
        updated_by=other_creator.id,
    )
    invoices = [
        SupplierInvoice(
            id=f"worklist-invoice-{index}",
            organization_id=organization.id,
            supplier_id=supplier.id,
            invoice_number=f"WORKLIST-INV-{index}",
            invoice_date=date(2026, 11, 1),
            due_date=date(2026, 12, 1),
            currency_code="XAF",
            subtotal=amount,
            tax_amount=Decimal("0.00"),
            total_amount=amount,
            status=SupplierInvoiceStatus.APPROVED,
            created_by=creator.id,
            updated_by=manager.id,
            approved_by=manager.id,
            approved_at=now,
        )
        for index, amount in enumerate(
            (Decimal("100.00"), Decimal("60.00"), Decimal("40.00")),
            start=1,
        )
    ]
    payments = [
        SupplierPayment(
            id="worklist-payment-1",
            organization_id=organization.id,
            supplier_id=supplier.id,
            payment_reference="WORKLIST-PAY-100",
            payment_date=date(2026, 11, 20),
            currency_code="XAF",
            amount=Decimal("100.00"),
            payment_method=SupplierPaymentMethod.BANK_TRANSFER.value,
            idempotency_key="worklist-payment-key-1",
            created_by=creator.id,
        ),
        SupplierPayment(
            id="worklist-payment-2",
            organization_id=organization.id,
            supplier_id=supplier.id,
            payment_reference="WORKLIST-PAY-060",
            payment_date=date(2026, 11, 19),
            currency_code="XAF",
            amount=Decimal("60.00"),
            payment_method=SupplierPaymentMethod.CHEQUE.value,
            idempotency_key="worklist-payment-key-2",
            created_by=creator.id,
        ),
        SupplierPayment(
            id="worklist-payment-3",
            organization_id=organization.id,
            supplier_id=supplier.id,
            payment_reference="WORKLIST-PAY-040",
            payment_date=date(2026, 11, 18),
            currency_code="XAF",
            amount=Decimal("40.00"),
            payment_method=SupplierPaymentMethod.BANK_TRANSFER.value,
            idempotency_key="worklist-payment-key-3",
            created_by=creator.id,
        ),
        # Same-date row exercises the payment-id tie-breaker in keyset order.
        SupplierPayment(
            id="worklist-payment-0",
            organization_id=organization.id,
            supplier_id=supplier.id,
            payment_reference="WORKLIST-PAY-000",
            payment_date=date(2026, 11, 18),
            currency_code="XAF",
            amount=Decimal("15.00"),
            payment_method=SupplierPaymentMethod.CASH.value,
            idempotency_key="worklist-payment-key-0",
            created_by=creator.id,
        ),
        SupplierPayment(
            id="worklist-other-tenant-payment",
            organization_id=other_organization.id,
            supplier_id=other_supplier.id,
            payment_reference="OTHER-TENANT-PAY",
            payment_date=date(2026, 11, 21),
            currency_code="EUR",
            amount=Decimal("999.00"),
            payment_method=SupplierPaymentMethod.BANK_TRANSFER.value,
            idempotency_key="worklist-other-tenant-key",
            created_by=other_creator.id,
        ),
    ]
    allocations = [
        SupplierPaymentAllocation(
            id="worklist-allocation-1",
            organization_id=organization.id,
            payment_id=payments[0].id,
            invoice_id=invoices[0].id,
            supplier_id=supplier.id,
            amount=Decimal("100.00"),
            idempotency_key="worklist-allocation-key-1",
            created_by=creator.id,
        ),
        SupplierPaymentAllocation(
            id="worklist-allocation-2",
            organization_id=organization.id,
            payment_id=payments[1].id,
            invoice_id=invoices[1].id,
            supplier_id=supplier.id,
            amount=Decimal("20.00"),
            idempotency_key="worklist-allocation-key-2",
            created_by=creator.id,
        ),
        SupplierPaymentAllocation(
            id="worklist-allocation-3",
            organization_id=organization.id,
            payment_id=payments[2].id,
            invoice_id=invoices[2].id,
            supplier_id=supplier.id,
            amount=Decimal("40.00"),
            idempotency_key="worklist-allocation-key-3",
            created_by=creator.id,
        ),
    ]
    reversal = SupplierPaymentReversal(
        id="worklist-reversal-3",
        organization_id=organization.id,
        payment_id=payments[2].id,
        reason="Duplicate instruction",
        reversed_by=manager.id,
        reversed_at=now,
    )
    db_session.add_all(
        [
            organization,
            other_organization,
            creator,
            manager,
            other_creator,
            supplier,
            other_supplier,
            *invoices,
            *payments,
            *allocations,
            reversal,
        ]
    )
    await db_session.commit()

    audit_before = (
        await db_session.scalars(
            select(AuditLog).where(AuditLog.organization_id == organization.id)
        )
    ).all()
    service = SupplierPaymentService(db_session)
    legacy_detail = await service.get(organization.id, payments[0].id)
    assert legacy_detail["supplier_code"] == supplier.code
    assert legacy_detail["supplier_name"] == supplier.legal_name
    assert legacy_detail["supplier_identity_source"] == "CURRENT_SUPPLIER_MASTER"
    first_page = await service.list_payments(organization.id, limit=2)

    # Exercise the exact keyset boundary between two rows sharing a payment
    # date: the last row on page one and the first row on page two are ordered
    # by the descending payment id tie-breaker.
    tied_date_page = await service.list_payments(organization.id, limit=3)
    assert [item["id"] for item in tied_date_page["items"]] == [
        "worklist-payment-1",
        "worklist-payment-2",
        "worklist-payment-3",
    ]
    assert tied_date_page["next_cursor"] is not None
    tied_date_continuation = await service.list_payments(
        organization.id, limit=1, cursor=tied_date_page["next_cursor"]
    )
    assert [item["id"] for item in tied_date_continuation["items"]] == [
        "worklist-payment-0"
    ]
    assert tied_date_continuation["next_cursor"] is None

    # Detail and worklist must expose the same active and historical allocation facts.
    assert legacy_detail["active_allocated_amount"] == first_page["items"][0]["active_allocated_amount"]
    assert legacy_detail["active_allocation_count"] == first_page["items"][0]["active_allocation_count"]
    assert legacy_detail["historical_allocated_amount"] == first_page["items"][0]["historical_allocated_amount"]
    assert legacy_detail["historical_allocation_count"] == first_page["items"][0]["historical_allocation_count"]

    assert [item["id"] for item in first_page["items"]] == [
        "worklist-payment-1",
        "worklist-payment-2",
    ]
    assert first_page["items"][0]["status"] == "FULLY_ALLOCATED"
    assert first_page["items"][0]["allocated_amount"] == Decimal("100.00")
    assert first_page["items"][0]["unapplied_amount"] == Decimal("0.00")
    assert first_page["items"][0]["active_allocated_amount"] == Decimal("100.00")
    assert first_page["items"][0]["active_allocation_count"] == 1
    assert first_page["items"][0]["historical_allocated_amount"] == Decimal("100.00")
    assert first_page["items"][0]["historical_allocation_count"] == 1
    assert first_page["items"][1]["status"] == "PARTIALLY_ALLOCATED"
    assert first_page["items"][1]["allocated_amount"] == Decimal("20.00")
    assert first_page["items"][1]["unapplied_amount"] == Decimal("40.00")
    assert first_page["items"][1]["active_allocated_amount"] == Decimal("20.00")
    assert first_page["items"][1]["active_allocation_count"] == 1
    assert first_page["items"][1]["historical_allocated_amount"] == Decimal("20.00")
    assert first_page["items"][1]["historical_allocation_count"] == 1
    assert first_page["items"][0]["supplier_name"] == supplier.legal_name
    assert first_page["items"][0]["supplier_code"] == supplier.code
    assert first_page["items"][0]["supplier_identity_source"] == "CURRENT_SUPPLIER_MASTER"
    assert first_page["next_cursor"] is not None

    # A payment inserted ahead of the cursor after page one must not shift
    # the continuation or appear again in the already-traversed range.
    db_session.add(
        SupplierPayment(
            id="worklist-payment-inserted-after-page-one",
            organization_id=organization.id,
            supplier_id=supplier.id,
            payment_reference="WORKLIST-PAY-INSERTED",
            payment_date=date(2026, 11, 21),
            currency_code="XAF",
            amount=Decimal("5.00"),
            payment_method=SupplierPaymentMethod.CHEQUE.value,
            idempotency_key="worklist-payment-key-inserted",
            created_by=creator.id,
        )
    )
    # A row inserted behind the issued cursor is eligible for a later page.
    # Keep its date older than the cursor boundary; it must not disturb the
    # already-traversed first page, but it may be observed during continuation.
    db_session.add(
        SupplierPayment(
            id="worklist-payment-zz-inserted-behind-cursor",
            organization_id=organization.id,
            supplier_id=supplier.id,
            payment_reference="WORKLIST-PAY-INSERTED-BEHIND",
            payment_date=date(2026, 11, 18),
            currency_code="XAF",
            amount=Decimal("7.00"),
            payment_method=SupplierPaymentMethod.CHEQUE.value,
            idempotency_key="worklist-payment-key-inserted-behind",
            created_by=creator.id,
        )
    )
    await db_session.commit()

    second_page = await service.list_payments(
        organization.id,
        limit=3,
        cursor=first_page["next_cursor"],
    )
    assert [item["id"] for item in second_page["items"]] == [
        "worklist-payment-zz-inserted-behind-cursor",
        "worklist-payment-3",
        "worklist-payment-0",
    ]
    # The new older row is visible behind the cursor; equal-date rows then
    # follow the descending payment-id tie-breaker.
    inserted_behind = second_page["items"][0]
    assert inserted_behind["id"] == "worklist-payment-zz-inserted-behind-cursor"
    assert inserted_behind["status"] == "UNAPPLIED"
    assert inserted_behind["amount"] == Decimal("7.00")
    assert inserted_behind["active_allocated_amount"] == Decimal("0.00")
    assert inserted_behind["historical_allocated_amount"] == Decimal("0.00")

    reversed_item = second_page["items"][1]
    assert reversed_item["status"] == "REVERSED"
    assert reversed_item["allocated_amount"] == Decimal("0.00")
    assert reversed_item["unapplied_amount"] == Decimal("0.00")
    assert reversed_item["allocation_count"] == 0
    assert reversed_item["active_allocated_amount"] == Decimal("0.00")
    assert reversed_item["active_allocation_count"] == 0
    assert reversed_item["historical_allocated_amount"] == Decimal("40.00")
    assert reversed_item["historical_allocation_count"] == 1
    assert reversed_item["reversal_id"] == "worklist-reversal-3"

    # The final same-date row is the unapplied payment with the lower id.
    final_item = second_page["items"][2]
    assert final_item["id"] == "worklist-payment-0"
    assert final_item["status"] == "UNAPPLIED"
    assert final_item["amount"] == Decimal("15.00")
    assert final_item["active_allocated_amount"] == Decimal("0.00")
    assert final_item["historical_allocated_amount"] == Decimal("0.00")

    reversed_detail = await service.get(organization.id, payments[2].id)
    assert reversed_detail["status"] == reversed_item["status"] == "REVERSED"
    assert reversed_detail["active_allocated_amount"] == reversed_item["active_allocated_amount"] == Decimal("0.00")
    assert reversed_detail["active_allocation_count"] == reversed_item["active_allocation_count"] == 0
    assert reversed_detail["historical_allocated_amount"] == reversed_item["historical_allocated_amount"] == Decimal("40.00")
    assert reversed_detail["historical_allocation_count"] == reversed_item["historical_allocation_count"] == 1
    worklist_item = SupplierPaymentWorklistItem.model_validate(reversed_item)
    assert worklist_item.historical_allocated_amount == Decimal("40.00")
    assert reversed_item["reversal_reason"] == "Duplicate instruction"
    assert reversed_item["reversed_by"] == manager.id
    worklist_response = SupplierPaymentWorklistItem.model_validate(reversed_item)
    assert worklist_response.reversal_reason == "Duplicate instruction"
    assert second_page["next_cursor"] is None

    fully_allocated = await service.list_payments(
        organization.id,
        status_filter=SupplierPaymentWorklistStatus.FULLY_ALLOCATED,
    )
    assert [item["id"] for item in fully_allocated["items"]] == ["worklist-payment-1"]

    bank_transfers = await service.list_payments(
        organization.id,
        payment_method=SupplierPaymentMethod.BANK_TRANSFER.value,
    )
    assert {item["id"] for item in bank_transfers["items"]} == {
        "worklist-payment-1",
        "worklist-payment-3",
    }

    inclusive_dates = await service.list_payments(
        organization.id,
        start_date=date(2026, 11, 19),
        end_date=date(2026, 11, 20),
    )
    assert {item["id"] for item in inclusive_dates["items"]} == {
        "worklist-payment-1",
        "worklist-payment-2",
    }

    with pytest.raises(HTTPException) as incompatible_cursor:
        await service.list_payments(
            organization.id,
            status_filter=SupplierPaymentWorklistStatus.FULLY_ALLOCATED,
            cursor=first_page["next_cursor"],
        )
    assert incompatible_cursor.value.status_code == 422

    with pytest.raises(HTTPException) as invalid_dates:
        await service.list_payments(
            organization.id,
            start_date=date(2026, 11, 21),
            end_date=date(2026, 11, 20),
        )
    assert invalid_dates.value.status_code == 422

    all_tenant_ids = {
        item["id"]
        for item in (await service.list_payments(organization.id, limit=100))["items"]
    }
    assert "worklist-other-tenant-payment" not in all_tenant_ids

    audit_after = (
        await db_session.scalars(
            select(AuditLog).where(AuditLog.organization_id == organization.id)
        )
    ).all()
    assert len(audit_after) == len(audit_before)

    # Reproduce a legacy/persisted inconsistency: reversal must not bypass
    # the invariant that retained allocation history cannot exceed payment amount.
    allocations[2].amount = Decimal("101.00")
    await db_session.commit()
    with pytest.raises(HTTPException) as inconsistent_reversed_payment:
        await service.list_payments(organization.id, limit=100)
    assert inconsistent_reversed_payment.value.status_code == 409
    assert inconsistent_reversed_payment.value.detail == (
        "Supplier payment allocations exceed its recorded amount"
    )

    # The payment detail read model must enforce the same historical invariant.
    with pytest.raises(HTTPException) as inconsistent_reversed_detail:
        await service.get(organization.id, payments[2].id)
    assert inconsistent_reversed_detail.value.status_code == 409
    assert inconsistent_reversed_detail.value.detail == (
        "Supplier payment allocations exceed its recorded amount"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [True, False, 1.0, "1", 0, 101])
async def test_supplier_payment_worklist_rejects_invalid_limit_before_database_access(limit):
    session = SimpleNamespace(execute=AsyncMock())
    service = SupplierPaymentService(session)

    with pytest.raises(HTTPException) as invalid_limit:
        await service.list_payments("organization-1", limit=limit)

    assert invalid_limit.value.status_code == 422
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", [1, "", "x" * 1025])
async def test_supplier_payment_worklist_rejects_invalid_cursor_before_database_access(cursor):
    session = SimpleNamespace(execute=AsyncMock())
    service = SupplierPaymentService(session)

    with pytest.raises(HTTPException) as invalid_cursor:
        await service.list_payments("organization-1", cursor=cursor)

    assert invalid_cursor.value.status_code == 422
    session.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "payload",
    [
        b'{"version":2,"version":2,"organization_id":"cursor-org","filters":{},"payment_date":"2026-11-29","payment_id":"payment-123"}',
        b'{"version":2,"organization_id":"cursor-org","filters":{},"payment_date":"20261129","payment_id":"payment-123"}',
        b'{"version":true,"organization_id":"cursor-org","filters":{},"payment_date":"2026-11-29","payment_id":"payment-123"}',
    ],
)
def test_supplier_payment_worklist_cursor_rejects_ambiguous_signed_payload(payload):
    signature = SupplierPaymentService._worklist_cursor_signature(payload)
    payload_part = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    signature_part = base64.urlsafe_b64encode(signature).decode("ascii").rstrip("=")
    cursor = f"{payload_part}.{signature_part}"
    filters = SupplierPaymentService._worklist_cursor_filters(
        supplier_id=None, status_filter=None, payment_method=None,
        start_date=None, end_date=None,
    )

    with pytest.raises(HTTPException) as invalid_cursor:
        SupplierPaymentService._decode_worklist_cursor(cursor, "cursor-org", filters)

    assert invalid_cursor.value.status_code == 422


def test_supplier_payment_worklist_cursor_is_signed_and_rejects_tampering():
    filters = SupplierPaymentService._worklist_cursor_filters(
        supplier_id=None,
        status_filter=None,
        payment_method=None,
        start_date=None,
        end_date=None,
    )
    payment_date = date(2026, 11, 29)
    cursor = SupplierPaymentService._encode_worklist_cursor(
        "cursor-org",
        filters,
        payment_date,
        "payment-123",
    )

    assert cursor.count(".") == 1
    assert SupplierPaymentService._decode_worklist_cursor(
        cursor, "cursor-org", filters
    ) == (payment_date, "payment-123")

    payload_part, signature_part = cursor.split(".")
    replacement = "A" if payload_part[0] != "A" else "B"
    tampered_payload = f"{replacement}{payload_part[1:]}.{signature_part}"
    with pytest.raises(HTTPException) as invalid_signature:
        SupplierPaymentService._decode_worklist_cursor(
            tampered_payload, "cursor-org", filters
        )
    assert invalid_signature.value.status_code == 422

    replacement = "A" if signature_part[0] != "A" else "B"
    tampered_signature = f"{payload_part}.{replacement}{signature_part[1:]}"
    with pytest.raises(HTTPException) as invalid_mac:
        SupplierPaymentService._decode_worklist_cursor(
            tampered_signature, "cursor-org", filters
        )
    assert invalid_mac.value.status_code == 422

    legacy_unsigned_cursor = (
        base64.urlsafe_b64encode(b'{"version":1}').decode("ascii").rstrip("=")
    )
    with pytest.raises(HTTPException) as legacy_cursor:
        SupplierPaymentService._decode_worklist_cursor(
            legacy_unsigned_cursor, "cursor-org", filters
        )
    assert legacy_cursor.value.status_code == 422


@pytest.mark.parametrize("cursor_suffix", ["=", ".extra"])
def test_supplier_payment_worklist_cursor_rejects_noncanonical_framing(cursor_suffix):
    filters = SupplierPaymentService._worklist_cursor_filters(
        supplier_id=None,
        status_filter=None,
        payment_method=None,
        start_date=None,
        end_date=None,
    )
    cursor = SupplierPaymentService._encode_worklist_cursor(
        "cursor-org", filters, date(2026, 11, 29), "payment-123"
    )

    with pytest.raises(HTTPException) as invalid_cursor:
        SupplierPaymentService._decode_worklist_cursor(
            cursor + cursor_suffix, "cursor-org", filters
        )

    assert invalid_cursor.value.status_code == 422


def test_supplier_payment_worklist_cursor_is_bound_to_tenant_and_filters():
    filters = SupplierPaymentService._worklist_cursor_filters(
        supplier_id=None,
        status_filter=None,
        payment_method=None,
        start_date=None,
        end_date=None,
    )
    cursor = SupplierPaymentService._encode_worklist_cursor(
        "cursor-org", filters, date(2026, 11, 29), "payment-123"
    )
    other_filters = SupplierPaymentService._worklist_cursor_filters(
        supplier_id="supplier-2",
        status_filter=None,
        payment_method=None,
        start_date=None,
        end_date=None,
    )

    for organization_id, requested_filters in (
        ("another-org", filters),
        ("cursor-org", other_filters),
    ):
        with pytest.raises(HTTPException) as invalid_cursor:
            SupplierPaymentService._decode_worklist_cursor(
                cursor, organization_id, requested_filters
            )
        assert invalid_cursor.value.status_code == 422


def test_supplier_payment_worklist_cursor_rejects_duplicate_nested_json_keys():
    payload = (
        b'{"version":2,"organization_id":"cursor-org",'
        b'"filters":{"supplier_id":null,"supplier_id":null,"status":null,'
        b'"payment_method":null,"start_date":null,"end_date":null},'
        b'"payment_date":"2026-11-29","payment_id":"payment-123"}'
    )
    payload_part = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    signature_part = base64.urlsafe_b64encode(
        SupplierPaymentService._worklist_cursor_signature(payload)
    ).decode("ascii").rstrip("=")
    cursor = f"{payload_part}.{signature_part}"
    filters = SupplierPaymentService._worklist_cursor_filters(
        supplier_id=None,
        status_filter=None,
        payment_method=None,
        start_date=None,
        end_date=None,
    )

    with pytest.raises(HTTPException) as invalid_cursor:
        SupplierPaymentService._decode_worklist_cursor(
            cursor, "cursor-org", filters
        )

    assert invalid_cursor.value.status_code == 422
