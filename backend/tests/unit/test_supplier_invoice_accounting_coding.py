from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateTable

import app.models  # noqa: F401 - register mapped tables for DDL compilation
from app.db.base import Base

from app.api.v1.supplier_invoices import router
from app.core.enums.users import MembershipRole
from app.schemas.supplier_invoice_accounting_coding import (
    SupplierInvoiceAccountingCodingCreate,
    SupplierInvoiceAccountingCodingDecision,
)
from app.services.permission_service import PermissionService


def test_coding_schema_normalizes_explicit_account_allocations() -> None:
    data = SupplierInvoiceAccountingCodingCreate(
        payable_account_id=" payable-1 ",
        tax_component_account_id=" tax-1 ",
        debit_allocations=[
            {
                "account_id": " expense-1 ",
                "amount": "100.00",
                "description": "  Operating expense  ",
            }
        ],
    )

    assert data.payable_account_id == "payable-1"
    assert data.tax_component_account_id == "tax-1"
    assert data.debit_allocations[0].account_id == "expense-1"
    assert data.debit_allocations[0].amount == Decimal("100.00")
    assert data.debit_allocations[0].description == "Operating expense"


@pytest.mark.parametrize("amount", ["0", "0.00", "-1.00"])
def test_coding_schema_rejects_non_positive_debit_allocations(amount: str) -> None:
    with pytest.raises(ValidationError):
        SupplierInvoiceAccountingCodingCreate(
            payable_account_id="payable-1",
            debit_allocations=[{"account_id": "expense-1", "amount": amount}],
        )


def test_coding_schema_rejects_duplicate_subtotal_accounts() -> None:
    with pytest.raises(ValidationError, match="may appear only once"):
        SupplierInvoiceAccountingCodingCreate(
            payable_account_id="payable-1",
            debit_allocations=[
                {"account_id": "expense-1", "amount": "40.00"},
                {"account_id": "expense-1", "amount": "60.00"},
            ],
        )


def test_coding_schema_rejects_payable_account_in_subtotal_allocations() -> None:
    with pytest.raises(ValidationError, match="Payable account"):
        SupplierInvoiceAccountingCodingCreate(
            payable_account_id="account-1",
            debit_allocations=[{"account_id": "account-1", "amount": "100.00"}],
        )


def test_coding_decision_normalizes_blank_reason_to_none() -> None:
    assert SupplierInvoiceAccountingCodingDecision(reason="   ").reason is None


def test_accountant_can_prepare_and_read_coding_but_cannot_decide_it() -> None:
    role = MembershipRole.ACCOUNTANT.value
    assert PermissionService.role_allows(role, "supplier_invoice:code_accounting")
    assert PermissionService.role_allows(role, "supplier_invoice:read_accounting_coding")
    assert not PermissionService.role_allows(role, "supplier_invoice:decide_accounting_coding")


def test_manager_can_read_and_decide_coding_but_cannot_prepare_it() -> None:
    role = MembershipRole.MANAGER.value
    assert PermissionService.role_allows(role, "supplier_invoice:read_accounting_coding")
    assert PermissionService.role_allows(role, "supplier_invoice:decide_accounting_coding")
    assert not PermissionService.role_allows(role, "supplier_invoice:code_accounting")


def test_auditor_is_read_only_for_accounting_coding() -> None:
    role = MembershipRole.AUDITOR.value
    assert PermissionService.role_allows(role, "supplier_invoice:read_accounting_coding")
    assert not PermissionService.role_allows(role, "supplier_invoice:code_accounting")
    assert not PermissionService.role_allows(role, "supplier_invoice:decide_accounting_coding")


def test_supplier_invoice_accounting_coding_routes_are_registered() -> None:
    routes = {
        (route.path, method)
        for route in router.routes
        for method in getattr(route, "methods", set())
    }
    assert ("/{invoice_id}/accounting-coding", "POST") in routes
    assert ("/{invoice_id}/accounting-coding", "GET") in routes
    assert ("/{invoice_id}/accounting-coding/{coding_id}/approve", "POST") in routes
    assert ("/{invoice_id}/accounting-coding/{coding_id}/reject", "POST") in routes



def test_postgresql_only_coding_checks_are_not_emitted_for_sqlite() -> None:
    table = Base.metadata.tables["supplier_invoice_accounting_codings"]
    sqlite_ddl = str(CreateTable(table).compile(dialect=sqlite.dialect()))
    postgres_ddl = str(CreateTable(table).compile(dialect=postgresql.dialect()))

    assert "btrim" not in sqlite_ddl
    assert "btrim" in postgres_ddl
