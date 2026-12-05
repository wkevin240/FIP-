from datetime import date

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

    # This is a SQL-shape regression test, not a substitute for the PostgreSQL
    # behavioral contract documented in AP_AGING_QUERY_PLAN_RUNBOOK.md.
    rows = await repository.aggregate_approved_exposure_aging(
        "tenant-query-contract", date(2026, 12, 5)
    )

    assert rows == []
    compiled = session.statement.compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).lower().split())

    assert "supplier_payment_reversals" in sql
    assert "left outer join supplier_payment_reversals" in sql
    assert "supplier_payment_reversals.id is null" in sql
    assert "supplier_payment_allocations.organization_id =" in sql
    assert "supplier_invoices.organization_id =" in sql
    assert "suppliers.organization_id = supplier_invoices.organization_id" in sql
    assert "supplier_payments.currency_code != supplier_invoices.currency_code" in sql
    assert "supplier_payment_allocations.supplier_id != supplier_invoices.supplier_id" in sql
    assert "group by supplier_invoices.supplier_id, suppliers.legal_name, supplier_invoices.currency_code" in sql
    assert "supplier_invoices.status =" in sql
    assert "overallocated_invoice_count" in sql


def test_ap_aging_statement_builder_exposes_exact_tenant_and_date_parameters() -> None:
    from app.repositories.supplier_invoice_repository import SupplierInvoiceRepository

    class NoExecuteSession:
        async def execute(self, statement):
            raise AssertionError("Statement construction must not execute SQL")

    statement = SupplierInvoiceRepository(NoExecuteSession()).build_approved_exposure_aging_statement(
        "tenant-explain-contract", date(2026, 12, 5)
    )
    compiled = statement.compile(dialect=postgresql.dialect())
    sql = " ".join(str(compiled).lower().split())
    parameters = compiled.params

    assert "supplier_invoices.organization_id =" in sql
    assert "supplier_payment_allocations.organization_id =" in sql
    assert "supplier_payment_reversals.id is null" in sql
    assert "overdue_1_30_amount" in sql
    assert "overdue_31_60_amount" in sql
    assert "overdue_61_90_amount" in sql
    assert "overdue_90_plus_amount" in sql
    assert "overallocated_invoice_count" in sql
    assert "tenant-explain-contract" in parameters.values()
    assert date(2026, 12, 5) in parameters.values()
