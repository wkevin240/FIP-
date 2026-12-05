from decimal import Decimal
from types import SimpleNamespace

from app.services.supplier_payment_ledger_link_service import SupplierPaymentLedgerLinkService


def posting(account_id: str, debit: str, credit: str):
    return SimpleNamespace(
        account_id=account_id,
        debit=Decimal(debit),
        credit=Decimal(credit),
    )


def test_supplier_payment_ledger_debits_must_match_allocated_payable_accounts():
    expected = {
        "payable-domestic": Decimal("700.00"),
        "payable-services": Decimal("300.00"),
    }
    rows = [
        posting("payable-domestic", "700.00", "0.00"),
        posting("payable-services", "300.00", "0.00"),
        posting("bank-main", "0.00", "1000.00"),
    ]

    assert SupplierPaymentLedgerLinkService._payable_debits_match(
        expected, rows, "bank-main"
    )


def test_supplier_payment_ledger_link_rejects_balanced_but_unrelated_debit():
    expected = {"payable-domestic": Decimal("1000.00")}
    rows = [
        posting("office-expense", "1000.00", "0.00"),
        posting("bank-main", "0.00", "1000.00"),
    ]

    assert not SupplierPaymentLedgerLinkService._payable_debits_match(
        expected, rows, "bank-main"
    )


def test_supplier_payment_ledger_link_rejects_wrong_payable_amount():
    expected = {"payable-domestic": Decimal("1000.00")}
    rows = [
        posting("payable-domestic", "999.99", "0.00"),
        posting("bank-main", "0.00", "1000.00"),
    ]

    assert not SupplierPaymentLedgerLinkService._payable_debits_match(
        expected, rows, "bank-main"
    )


def test_supplier_payment_ledger_link_rejects_non_bank_credit_line():
    expected = {"payable-domestic": Decimal("1000.00")}
    rows = [
        posting("payable-domestic", "1000.00", "0.00"),
        posting("unrelated-account", "0.00", "1000.00"),
        posting("bank-main", "0.00", "1000.00"),
    ]

    assert not SupplierPaymentLedgerLinkService._payable_debits_match(
        expected, rows, "bank-main"
    )
