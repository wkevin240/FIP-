from datetime import date, timedelta

import pytest
from sqlalchemy.dialects import postgresql

from app.repositories.supplier_invoice_repository import SupplierInvoiceRepository


@pytest.mark.asyncio
async def test_ap_aging_query_keeps_reversal_tenant_and_currency_guards() -> None:
    class EmptyMappings:
        def mappings(self):
            return self

        def all(self):
            return []

    class CapturingSession:
        statement = None

        async def execute(self, statement):
            self.statement = statement
            return EmptyMappings()

    session = CapturingSession()
    repository = SupplierInvoiceRepository(session)
    as_of_date = date(2026, 12, 5)

    # This is a SQL-shape regression test, not a substitute for the PostgreSQL
    # behavioral contract documented in AP_AGING_QUERY_PLAN_RUNBOOK.md.
    rows = await repository.aggregate_approved_exposure_aging(
        "tenant-query-contract", as_of_date
    )

    assert rows == []
    compiled = session.statement.compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).lower().split())

    # Tenant, reversal, supplier and currency integrity must remain in SQL.
    assert "supplier_payment_reversals" in sql
    assert "left outer join supplier_payment_reversals" in sql
    assert "supplier_payment_reversals.id is null" in sql
    assert "supplier_payment_allocations.organization_id =" in sql
    assert "supplier_invoices.organization_id =" in sql
    assert "suppliers.organization_id = supplier_invoices.organization_id" in sql
    assert "supplier_payments.currency_code !=" in sql
    assert "supplier_payment_allocations.supplier_id !=" in sql
    assert "group by supplier_invoices.supplier_id, suppliers.legal_name, supplier_invoices.currency_code" in sql
    assert "supplier_invoices.status =" in sql
    assert "overallocated_invoice_count" in sql

    # All five buckets must be computed by the database, using half-open
    # overdue ranges so a due date belongs to exactly one bucket.
    for label in (
        "current_amount",
        "overdue_1_30_amount",
        "overdue_31_60_amount",
        "overdue_61_90_amount",
        "overdue_90_plus_amount",
    ):
        assert f"as {label}" in sql

    assert sql.count("supplier_invoices.due_date >=") >= 4
    assert sql.count("supplier_invoices.due_date <") >= 4
    assert set(compiled.params.values()).issuperset(
        {
            as_of_date,
            as_of_date - timedelta(days=30),
            as_of_date - timedelta(days=60),
            as_of_date - timedelta(days=90),
        }
    )

    # Settled invoices are omitted, but invalid or over-allocated invoices
    # remain visible so the service can raise its integrity error.
    assert "supplier_invoices.total_amount -" in sql
    assert "overallocated_invoice_count" in sql
    assert " != " in sql
    assert " > " in sql
