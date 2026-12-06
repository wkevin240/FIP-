from __future__ import annotations

import pytest

from scripts.compare_ap_aging_results import compare_ap_aging_results


def row(**overrides):
    values = {
        "supplier_id": "supplier-key",
        "currency_code": "XAF",
        "current_amount": "10.00",
        "overdue_1_30_amount": "0",
        "overdue_31_60_amount": "0",
        "overdue_61_90_amount": "0",
        "overdue_90_plus_amount": "0",
        "overallocated_invoice_count": 0,
    }
    return {**values, **overrides}


def test_comparison_is_order_independent_and_decimal_exact() -> None:
    first = row()
    second = row(supplier_id="another-key", currency_code="EUR", current_amount="2.5")
    result = compare_ap_aging_results([first, second], [second, first])
    assert result == {"equivalent": True, "baseline_rows": 2, "candidate_rows": 2, "differences": []}


def test_comparison_detects_bucket_and_integrity_counter_changes() -> None:
    result = compare_ap_aging_results([row()], [row(current_amount="9.99", overallocated_invoice_count=1)])
    assert result["equivalent"] is False
    assert [item["field"] for item in result["differences"]] == ["current_amount", "overallocated_invoice_count"]


def test_comparison_detects_missing_and_added_supplier_currency_groups() -> None:
    result = compare_ap_aging_results([row()], [row(supplier_id="other-supplier")])
    assert [item["field"] for item in result["differences"]] == ["__row__", "__row__"]


@pytest.mark.parametrize("field,value", [
    ("supplier_id", None), ("supplier_id", 123), ("supplier_id", ""), ("supplier_id", "   "),
    ("currency_code", None), ("currency_code", 456), ("currency_code", ""), ("currency_code", "  "),
])
def test_comparison_rejects_missing_or_non_string_identity(field, value) -> None:
    with pytest.raises(ValueError, match="identity field"):
        compare_ap_aging_results([row(**{field: value})], [])


@pytest.mark.parametrize("field,value", [
    ("supplier_id", " supplier-key"), ("supplier_id", "supplier-key "),
    ("currency_code", " XAF"), ("currency_code", "XAF "),
])
def test_comparison_rejects_surrounding_identity_whitespace(field, value) -> None:
    with pytest.raises(ValueError, match="surrounding whitespace"):
        compare_ap_aging_results([row(**{field: value})], [])


@pytest.mark.parametrize("rows", [
    [row(), row()], [row(current_amount="NaN")], [row(current_amount=True)],
    [row(overallocated_invoice_count=-1)], [row(overallocated_invoice_count=0.5)],
    [{**row(), "overdue_90_plus_amount": None}],
])
def test_comparison_rejects_duplicate_or_invalid_result_rows(rows) -> None:
    with pytest.raises(ValueError):
        compare_ap_aging_results(rows, [])


@pytest.mark.parametrize("extra", [
    {"new_financial_bucket": "999999.99"},
    {"new_integrity_counter": 7},
])
def test_comparison_rejects_unrecognized_fields_instead_of_ignoring_them(extra) -> None:
    with pytest.raises(ValueError, match="unsupported result fields"):
        compare_ap_aging_results([{**row(), **extra}], [row()])


def test_comparison_differences_do_not_disclose_supplier_currency_or_amounts() -> None:
    baseline = row(
        supplier_id="sensitive-supplier-baseline",
        currency_code="XAF",
        current_amount="987654321.12",
    )
    candidate = row(
        supplier_id="sensitive-supplier-candidate",
        currency_code="EUR",
        current_amount="123456789.98",
    )

    result = compare_ap_aging_results([baseline], [candidate])
    rendered = repr(result)

    assert result["equivalent"] is False
    assert "sensitive-supplier-baseline" not in rendered
    assert "sensitive-supplier-candidate" not in rendered
    assert "987654321.12" not in rendered
    assert "123456789.98" not in rendered
    assert "XAF" not in rendered
    assert "EUR" not in rendered
    assert all(set(item) == {"field"} for item in result["differences"])


@pytest.mark.parametrize("bad_rows", [
    [row(supplier_id="private-supplier"), row(supplier_id="private-supplier")],
    [row(supplier_id="private-supplier", current_amount="private-amount")],
    [row(supplier_id="private-supplier", current_amount="NaN")],
    [row(supplier_id="private-supplier", overallocated_invoice_count=-1)],
])
def test_validation_errors_do_not_disclose_row_identity_or_values(bad_rows) -> None:
    with pytest.raises(ValueError) as exc_info:
        compare_ap_aging_results(bad_rows, [])

    message = str(exc_info.value)
    assert "private-supplier" not in message
    assert "private-amount" not in message
    assert "XAF" not in message


def test_comparison_accepts_large_integral_count_without_decimal_modulo_overflow() -> None:
    result = compare_ap_aging_results(
        [row(overallocated_invoice_count="1e1000000")],
        [row(overallocated_invoice_count="1e1000000")],
    )
    assert result["equivalent"] is True


def test_comparison_rejects_fractional_count_without_decimal_modulo() -> None:
    with pytest.raises(ValueError, match="non-negative integer"):
        compare_ap_aging_results([row(overallocated_invoice_count="1.5")], [])
