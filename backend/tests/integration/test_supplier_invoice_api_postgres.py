import os
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.api.dependencies import get_db
from app.core.enums.users import MembershipRole
from app.core.security import create_access_token
from app.main import create_application
from app.models.audit.audit_log import AuditLog
from app.models.membership import OrganizationMembership
from app.models.organization import Organization
from app.models.supplier import Supplier
from app.models.supplier_payment import (
    SupplierPayment,
    SupplierPaymentAllocation,
    SupplierPaymentReversal,
)
from app.models.user import User
from app.repositories.supplier_invoice_repository import SupplierInvoiceRepository


@pytest.mark.asyncio
async def test_supplier_invoice_api_preserves_workflow_and_tenant_boundary() -> None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    database_uri = (
        f"postgresql+asyncpg://{os.getenv('POSTGRES_USER', 'fip_user')}"
        f":{os.getenv('POSTGRES_PASSWORD', 'fip_password')}@{server}"
        f":{os.getenv('POSTGRES_PORT', '5432')}/{os.getenv('POSTGRES_DB', 'fip_db')}"
    )
    engine = create_async_engine(database_uri, pool_pre_ping=True)

    organization_id = "supplier-invoice-api-org"
    other_organization_id = "supplier-invoice-api-other-org"
    creator_id = "supplier-invoice-api-creator"
    approver_id = "supplier-invoice-api-approver"
    other_actor_id = "supplier-invoice-api-other-actor"
    supplier_id = "supplier-invoice-api-supplier"

    application = create_application()

    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )

        async def override_get_db():
            yield session

        application.dependency_overrides[get_db] = override_get_db

        try:
            session.add_all(
                [
                    Organization(id=organization_id, name="supplier-invoice-api-org"),
                    Organization(id=other_organization_id, name="supplier-invoice-api-other-org"),
                    User(
                        id=creator_id,
                        email="supplier-invoice-api-creator@example.invalid",
                        hashed_password="integration-only",
                        is_active=True,
                        is_superuser=False,
                    ),
                    User(
                        id=approver_id,
                        email="supplier-invoice-api-approver@example.invalid",
                        hashed_password="integration-only",
                        is_active=True,
                        is_superuser=False,
                    ),
                    User(
                        id=other_actor_id,
                        email="supplier-invoice-api-other-actor@example.invalid",
                        hashed_password="integration-only",
                        is_active=True,
                        is_superuser=False,
                    ),
                    OrganizationMembership(
                        user_id=creator_id,
                        organization_id=organization_id,
                        role=MembershipRole.ACCOUNTANT.value,
                        is_active=True,
                    ),
                    OrganizationMembership(
                        user_id=approver_id,
                        organization_id=organization_id,
                        role=MembershipRole.MANAGER.value,
                        is_active=True,
                    ),
                    OrganizationMembership(
                        user_id=other_actor_id,
                        organization_id=other_organization_id,
                        role=MembershipRole.MANAGER.value,
                        is_active=True,
                    ),
                    Supplier(
                        id=supplier_id,
                        organization_id=organization_id,
                        code="API-SUP-001",
                        legal_name="API Contract Supplier",
                        is_active=True,
                        created_by=creator_id,
                        updated_by=creator_id,
                    ),
                    Supplier(
                        id="supplier-invoice-api-other-supplier",
                        organization_id=organization_id,
                        code="API-SUP-002",
                        legal_name="Other API Contract Supplier",
                        is_active=True,
                        created_by=creator_id,
                        updated_by=creator_id,
                    ),
                ]
            )
            await session.flush()

            creator_token = create_access_token(creator_id, organization_id)
            approver_token = create_access_token(approver_id, organization_id)
            other_tenant_token = create_access_token(other_actor_id, other_organization_id)
            payload = {
                "supplier_id": supplier_id,
                "invoice_number": "API-INV-001",
                "invoice_date": "2026-09-15",
                "due_date": "2026-10-15",
                "currency_code": "XAF",
                "subtotal": "1000.00",
                "tax_amount": "180.00",
                "total_amount": "1180.00",
                "description": "API contract integration proof",
            }

            transport = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                created_response = await client.post(
                    "/api/v1/supplier-invoices/",
                    json=payload,
                    headers={"Authorization": f"Bearer {creator_token}"},
                )
                assert created_response.status_code == 201, created_response.text
                created = created_response.json()
                assert created["organization_id"] == organization_id
                assert created["status"] == "DRAFT"
                assert created["created_by"] == creator_id
                assert created["approved_by"] is None
                invoice_id = created["id"]

                self_approval = await client.post(
                    f"/api/v1/supplier-invoices/{invoice_id}/approve",
                    headers={"Authorization": f"Bearer {creator_token}"},
                )
                assert self_approval.status_code == 403
                assert "creator cannot approve" in self_approval.json()["detail"]

                approved_response = await client.post(
                    f"/api/v1/supplier-invoices/{invoice_id}/approve",
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert approved_response.status_code == 200, approved_response.text
                approved = approved_response.json()
                assert approved["status"] == "APPROVED"
                assert approved["approved_by"] == approver_id
                assert Decimal(approved["total_amount"]) == Decimal("1180.00")

                # Exercise the PostgreSQL aging aggregate with both active and reversed allocations.
                # The reversed allocation remains in the append-only history but must not reduce exposure.
                session.add_all(
                    [
                        SupplierPayment(
                            id="supplier-invoice-api-active-payment",
                            organization_id=organization_id,
                            supplier_id=supplier_id,
                            payment_reference="AGING-ACTIVE-001",
                            payment_date=date(2026, 10, 18),
                            currency_code="XAF",
                            amount=Decimal("300.00"),
                            payment_method="BANK_TRANSFER",
                            idempotency_key="aging-active-payment-key",
                            created_by=creator_id,
                        ),
                        SupplierPaymentAllocation(
                            id="supplier-invoice-api-active-allocation",
                            organization_id=organization_id,
                            payment_id="supplier-invoice-api-active-payment",
                            invoice_id=invoice_id,
                            supplier_id=supplier_id,
                            amount=Decimal("300.00"),
                            idempotency_key="aging-active-allocation-key",
                            created_by=creator_id,
                        ),
                        SupplierPayment(
                            id="supplier-invoice-api-reversed-payment",
                            organization_id=organization_id,
                            supplier_id=supplier_id,
                            payment_reference="AGING-REVERSED-001",
                            payment_date=date(2026, 10, 19),
                            currency_code="XAF",
                            amount=Decimal("100.00"),
                            payment_method="BANK_TRANSFER",
                            idempotency_key="aging-reversed-payment-key",
                            created_by=creator_id,
                        ),
                        SupplierPaymentAllocation(
                            id="supplier-invoice-api-reversed-allocation",
                            organization_id=organization_id,
                            payment_id="supplier-invoice-api-reversed-payment",
                            invoice_id=invoice_id,
                            supplier_id=supplier_id,
                            amount=Decimal("100.00"),
                            idempotency_key="aging-reversed-allocation-key",
                            created_by=creator_id,
                        ),
                        SupplierPaymentReversal(
                            id="supplier-invoice-api-payment-reversal",
                            organization_id=organization_id,
                            payment_id="supplier-invoice-api-reversed-payment",
                            idempotency_key="aging-reversal-key",
                            reason="Integration contract reversal",
                            reversed_by=approver_id,
                            reversed_at=datetime(2026, 10, 20, tzinfo=timezone.utc),
                        ),
                    ]
                )
                await session.flush()

                # A separately approved invoice that is fully allocated must not
                # contribute to any aging bucket, even when it is overdue.
                settled_payload = {
                    **payload,
                    "invoice_number": "API-INV-SETTLED-001",
                    "invoice_date": "2026-08-01",
                    "due_date": "2026-08-20",
                    "subtotal": "500.00",
                    "tax_amount": "0.00",
                    "total_amount": "500.00",
                }
                settled_created = await client.post(
                    "/api/v1/supplier-invoices/",
                    json=settled_payload,
                    headers={"Authorization": f"Bearer {creator_token}"},
                )
                assert settled_created.status_code == 201, settled_created.text
                settled_invoice_id = settled_created.json()["id"]
                settled_approved = await client.post(
                    f"/api/v1/supplier-invoices/{settled_invoice_id}/approve",
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert settled_approved.status_code == 200, settled_approved.text
                session.add_all(
                    [
                        SupplierPayment(
                            id="supplier-invoice-api-settled-payment",
                            organization_id=organization_id,
                            supplier_id=supplier_id,
                            payment_reference="AGING-SETTLED-001",
                            payment_date=date(2026, 10, 19),
                            currency_code="XAF",
                            amount=Decimal("500.00"),
                            payment_method="BANK_TRANSFER",
                            idempotency_key="aging-settled-payment-key",
                            created_by=creator_id,
                        ),
                        SupplierPaymentAllocation(
                            id="supplier-invoice-api-settled-allocation",
                            organization_id=organization_id,
                            payment_id="supplier-invoice-api-settled-payment",
                            invoice_id=settled_invoice_id,
                            supplier_id=supplier_id,
                            amount=Decimal("500.00"),
                            idempotency_key="aging-settled-allocation-key",
                            created_by=creator_id,
                        ),
                    ]
                )
                await session.flush()

                other_tenant_read = await client.get(
                    f"/api/v1/supplier-invoices/{invoice_id}",
                    headers={"Authorization": f"Bearer {other_tenant_token}"},
                )
                assert other_tenant_read.status_code == 404

                other_tenant_aging = await client.get(
                    "/api/v1/supplier-invoices/aging",
                    params={"as_of_date": "2026-10-20"},
                    headers={"Authorization": f"Bearer {other_tenant_token}"},
                )
                assert other_tenant_aging.status_code == 200, other_tenant_aging.text
                assert other_tenant_aging.json()["rows"] == []

                aging = await client.get(
                    "/api/v1/supplier-invoices/aging",
                    params={"as_of_date": "2026-10-20"},
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert aging.status_code == 200, aging.text
                rows = aging.json()["rows"]
                assert rows == [
                    {
                        "supplier_id": supplier_id,
                        "supplier_name": "API Contract Supplier",
                        "currency_code": "XAF",
                        "current_amount": "0.00",
                        "overdue_1_30_amount": "880.00",
                        "overdue_31_60_amount": "0.00",
                        "overdue_61_90_amount": "0.00",
                        "overdue_90_plus_amount": "0.00",
                        "total_amount": "880.00",
                    }
                ]

                # A cross-supplier allocation that exactly settles the invoice must
                # still be surfaced as an integrity error, not hidden by the zero
                # outstanding-balance filter in the aggregate query.
                session.add(
                    SupplierPayment(
                        id="supplier-invoice-api-mismatched-payment",
                        organization_id=organization_id,
                        supplier_id="supplier-invoice-api-other-supplier",
                        payment_reference="AGING-MISMATCHED-001",
                        payment_date=date(2026, 10, 19),
                        currency_code="XAF",
                        amount=Decimal("880.00"),
                        payment_method="BANK_TRANSFER",
                        idempotency_key="aging-mismatched-payment-key",
                        created_by=creator_id,
                    )
                )
                await session.flush()
                # PostgreSQL must reject the cross-supplier allocation at write time.
                # Isolate the expected integrity violation in a savepoint so the
                # surrounding API contract transaction remains usable.
                with pytest.raises(IntegrityError):
                    async with session.begin_nested():
                        session.add(
                            SupplierPaymentAllocation(
                                id="supplier-invoice-api-mismatched-allocation",
                                organization_id=organization_id,
                                payment_id="supplier-invoice-api-mismatched-payment",
                                invoice_id=invoice_id,
                                supplier_id=supplier_id,
                                amount=Decimal("880.00"),
                                idempotency_key="aging-mismatched-allocation-key",
                                created_by=creator_id,
                            )
                        )
                        await session.flush()

                # Confirm the failed allocation was not persisted, then prove
                # the session and the previously valid exposure remain usable.
                rejected_allocation = await session.scalar(
                    select(SupplierPaymentAllocation.id).where(
                        SupplierPaymentAllocation.organization_id == organization_id,
                        SupplierPaymentAllocation.id == "supplier-invoice-api-mismatched-allocation",
                    )
                )
                assert rejected_allocation is None

                after_rejected_write = await client.get(
                    "/api/v1/supplier-invoices/aging",
                    params={"as_of_date": "2026-10-20"},
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert after_rejected_write.status_code == 200, after_rejected_write.text
                assert after_rejected_write.json()["rows"] == rows


                # A payment in another currency must not be allocated to the XAF
                # invoice. Keep the expected database rejection inside a savepoint.
                session.add(
                    SupplierPayment(
                        id="supplier-invoice-api-cross-currency-payment",
                        organization_id=organization_id,
                        supplier_id=supplier_id,
                        payment_reference="AGING-CROSS-CURRENCY-001",
                        payment_date=date(2026, 10, 19),
                        currency_code="EUR",
                        amount=Decimal("100.00"),
                        payment_method="BANK_TRANSFER",
                        idempotency_key="aging-cross-currency-payment-key",
                        created_by=creator_id,
                    )
                )
                await session.flush()
                with pytest.raises(IntegrityError):
                    async with session.begin_nested():
                        session.add(
                            SupplierPaymentAllocation(
                                id="supplier-invoice-api-cross-currency-allocation",
                                organization_id=organization_id,
                                payment_id="supplier-invoice-api-cross-currency-payment",
                                invoice_id=invoice_id,
                                supplier_id=supplier_id,
                                amount=Decimal("100.00"),
                                idempotency_key="aging-cross-currency-allocation-key",
                                created_by=creator_id,
                            )
                        )
                        await session.flush()

                rejected_currency_allocation = await session.scalar(
                    select(SupplierPaymentAllocation.id).where(
                        SupplierPaymentAllocation.organization_id == organization_id,
                        SupplierPaymentAllocation.id == "supplier-invoice-api-cross-currency-allocation",
                    )
                )
                assert rejected_currency_allocation is None

                after_rejected_currency_write = await client.get(
                    "/api/v1/supplier-invoices/aging",
                    params={"as_of_date": "2026-10-20"},
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert after_rejected_currency_write.status_code == 200, after_rejected_currency_write.text
                assert after_rejected_currency_write.json()["rows"] == rows

                # Verify the SQL aggregate's exact bucket cutoffs against PostgreSQL.
                # Each approved invoice carries one unit so bucket conservation is explicit.
                boundary_due_dates = [
                    ("CURRENT", "2026-10-20"),
                    ("OVERDUE-01", "2026-10-19"),
                    ("OVERDUE-30", "2026-09-20"),
                    ("OVERDUE-31", "2026-09-19"),
                    ("OVERDUE-60", "2026-08-21"),
                    ("OVERDUE-61", "2026-08-20"),
                    ("OVERDUE-90", "2026-07-22"),
                    ("OVERDUE-91", "2026-07-21"),
                ]
                for suffix, due_date in boundary_due_dates:
                    boundary_payload = {
                        **payload,
                        "supplier_id": "supplier-invoice-api-other-supplier",
                        "invoice_number": f"API-AGING-{suffix}",
                        "invoice_date": "2026-07-01",
                        "due_date": due_date,
                        "currency_code": "XAF",
                        "subtotal": "1.00",
                        "tax_amount": "0.00",
                        "total_amount": "1.00",
                    }
                    boundary_created = await client.post(
                        "/api/v1/supplier-invoices/",
                        json=boundary_payload,
                        headers={"Authorization": f"Bearer {creator_token}"},
                    )
                    assert boundary_created.status_code == 201, boundary_created.text
                    boundary_id = boundary_created.json()["id"]
                    boundary_approved = await client.post(
                        f"/api/v1/supplier-invoices/{boundary_id}/approve",
                        headers={"Authorization": f"Bearer {approver_token}"},
                    )
                    assert boundary_approved.status_code == 200, boundary_approved.text

                boundary_aging = await client.get(
                    "/api/v1/supplier-invoices/aging",
                    params={"as_of_date": "2026-10-20"},
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert boundary_aging.status_code == 200, boundary_aging.text
                boundary_rows = boundary_aging.json()["rows"]
                boundary_row = next(
                    row for row in boundary_rows
                    if row["supplier_id"] == "supplier-invoice-api-other-supplier"
                )
                assert boundary_row == {
                    "supplier_id": "supplier-invoice-api-other-supplier",
                    "supplier_name": "Other API Contract Supplier",
                    "currency_code": "XAF",
                    "current_amount": "1.00",
                    "overdue_1_30_amount": "2.00",
                    "overdue_31_60_amount": "2.00",
                    "overdue_61_90_amount": "2.00",
                    "overdue_90_plus_amount": "1.00",
                    "total_amount": "8.00",
                }
                assert sum(
                    Decimal(boundary_row[key])
                    for key in (
                        "current_amount",
                        "overdue_1_30_amount",
                        "overdue_31_60_amount",
                        "overdue_61_90_amount",
                        "overdue_90_plus_amount",
                    )
                ) == Decimal("8.00")


                # A valid invoice in another currency must produce a separate
                # supplier/currency row; the report must never combine XAF and EUR.
                eur_payload = {
                    **payload,
                    "invoice_number": "API-AGING-EUR-001",
                    "invoice_date": "2026-10-01",
                    "due_date": "2026-10-20",
                    "currency_code": "EUR",
                    "subtotal": "25.00",
                    "tax_amount": "0.00",
                    "total_amount": "25.00",
                }
                eur_created = await client.post(
                    "/api/v1/supplier-invoices/",
                    json=eur_payload,
                    headers={"Authorization": f"Bearer {creator_token}"},
                )
                assert eur_created.status_code == 201, eur_created.text
                eur_invoice_id = eur_created.json()["id"]
                eur_approved = await client.post(
                    f"/api/v1/supplier-invoices/{eur_invoice_id}/approve",
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert eur_approved.status_code == 200, eur_approved.text

                multi_currency_aging = await client.get(
                    "/api/v1/supplier-invoices/aging",
                    params={"as_of_date": "2026-10-20"},
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert multi_currency_aging.status_code == 200, multi_currency_aging.text
                multi_currency_rows = multi_currency_aging.json()["rows"]
                eur_rows = [
                    row for row in multi_currency_rows
                    if row["supplier_id"] == supplier_id and row["currency_code"] == "EUR"
                ]
                xaf_rows = [
                    row for row in multi_currency_rows
                    if row["supplier_id"] == supplier_id and row["currency_code"] == "XAF"
                ]
                assert eur_rows == [{
                    "supplier_id": supplier_id,
                    "supplier_name": "API Contract Supplier",
                    "currency_code": "EUR",
                    "current_amount": "25.00",
                    "overdue_1_30_amount": "0.00",
                    "overdue_31_60_amount": "0.00",
                    "overdue_61_90_amount": "0.00",
                    "overdue_90_plus_amount": "0.00",
                    "total_amount": "25.00",
                }]
                assert xaf_rows == [{
                    "supplier_id": supplier_id,
                    "supplier_name": "API Contract Supplier",
                    "currency_code": "XAF",
                    "current_amount": "0.00",
                    "overdue_1_30_amount": "880.00",
                    "overdue_31_60_amount": "0.00",
                    "overdue_61_90_amount": "0.00",
                    "overdue_90_plus_amount": "0.00",
                    "total_amount": "880.00",
                }]


                # The database allocation guard must reject a cumulative amount
                # above the approved invoice total before it can become persisted.
                # Keep the failed second write inside a savepoint so the outer
                # integration transaction remains usable for the aggregate check.
                overallocated_payload = {
                    **payload,
                    "invoice_number": "API-INV-OVERALLOCATED-001",
                    "invoice_date": "2026-09-15",
                    "due_date": "2026-10-15",
                    "subtotal": "200.00",
                    "tax_amount": "0.00",
                    "total_amount": "200.00",
                }
                overallocated_created = await client.post(
                    "/api/v1/supplier-invoices/",
                    json=overallocated_payload,
                    headers={"Authorization": f"Bearer {creator_token}"},
                )
                assert overallocated_created.status_code == 201, overallocated_created.text
                overallocated_invoice_id = overallocated_created.json()["id"]
                overallocated_approved = await client.post(
                    f"/api/v1/supplier-invoices/{overallocated_invoice_id}/approve",
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert overallocated_approved.status_code == 200, overallocated_approved.text

                session.add_all([
                    SupplierPayment(
                        id="supplier-invoice-api-overalloc-payment-1",
                        organization_id=organization_id,
                        supplier_id=supplier_id,
                        payment_reference="AGING-OVERALLOC-001",
                        payment_date=date(2026, 10, 18),
                        currency_code="XAF",
                        amount=Decimal("150.00"),
                        payment_method="BANK_TRANSFER",
                        idempotency_key="aging-overalloc-payment-key-1",
                        created_by=creator_id,
                    ),
                    SupplierPayment(
                        id="supplier-invoice-api-overalloc-payment-2",
                        organization_id=organization_id,
                        supplier_id=supplier_id,
                        payment_reference="AGING-OVERALLOC-002",
                        payment_date=date(2026, 10, 19),
                        currency_code="XAF",
                        amount=Decimal("150.00"),
                        payment_method="BANK_TRANSFER",
                        idempotency_key="aging-overalloc-payment-key-2",
                        created_by=creator_id,
                    ),
                    SupplierPaymentAllocation(
                        id="supplier-invoice-api-overalloc-allocation-1",
                        organization_id=organization_id,
                        payment_id="supplier-invoice-api-overalloc-payment-1",
                        invoice_id=overallocated_invoice_id,
                        supplier_id=supplier_id,
                        amount=Decimal("150.00"),
                        idempotency_key="aging-overalloc-allocation-key-1",
                        created_by=creator_id,
                    ),
                ])
                await session.flush()

                with pytest.raises(IntegrityError, match="allocation exceeds supplier invoice outstanding amount"):
                    async with session.begin_nested():
                        session.add(
                            SupplierPaymentAllocation(
                                id="supplier-invoice-api-overalloc-allocation-2",
                                organization_id=organization_id,
                                payment_id="supplier-invoice-api-overalloc-payment-2",
                                invoice_id=overallocated_invoice_id,
                                supplier_id=supplier_id,
                                amount=Decimal("150.00"),
                                idempotency_key="aging-overalloc-allocation-key-2",
                                created_by=creator_id,
                            )
                        )
                        await session.flush()

                persisted_allocation_ids = set(
                    await session.scalars(
                        select(SupplierPaymentAllocation.id).where(
                            SupplierPaymentAllocation.organization_id == organization_id,
                            SupplierPaymentAllocation.invoice_id == overallocated_invoice_id,
                        )
                    )
                )
                assert persisted_allocation_ids == {"supplier-invoice-api-overalloc-allocation-1"}

                aggregate_rows = await SupplierInvoiceRepository(session).aggregate_approved_exposure_aging(
                    organization_id, date(2026, 10, 20)
                )
                overallocated_row = next(
                    row for row in aggregate_rows
                    if row["supplier_id"] == supplier_id and row["currency_code"] == "XAF"
                )
                assert overallocated_row["overallocated_invoice_count"] == 0
                assert sum(
                    overallocated_row[key]
                    for key in (
                        "current_amount",
                        "overdue_1_30_amount",
                        "overdue_31_60_amount",
                        "overdue_61_90_amount",
                        "overdue_90_plus_amount",
                    )
                ) == Decimal("930.00")

                guarded_aging = await client.get(
                    "/api/v1/supplier-invoices/aging",
                    params={"as_of_date": "2026-10-20"},
                    headers={"Authorization": f"Bearer {approver_token}"},
                )
                assert guarded_aging.status_code == 200, guarded_aging.text



            audit_rows = list(
                await session.scalars(
                    select(AuditLog)
                    .where(
                        AuditLog.organization_id == organization_id,
                        AuditLog.entity_type == "supplier_invoice",
                        AuditLog.entity_id == invoice_id,
                    )
                    .order_by(AuditLog.sequence_no)
                )
            )
            assert [row.action for row in audit_rows] == [
                "SUPPLIER_INVOICE_CREATED",
                "SUPPLIER_INVOICE_APPROVED",
            ]
            assert all(row.actor_id in {creator_id, approver_id} for row in audit_rows)
        finally:
            application.dependency_overrides.clear()
            await session.close()
            await transaction.rollback()
            await engine.dispose()
