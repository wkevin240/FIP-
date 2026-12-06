"""Exact semantic comparison for AP Aging aggregate result sets.

This module compares captured repository outputs; it does not query a database,
create fixtures, or infer accounting rules. Public errors deliberately identify
only the failing field/row position; tenant and financial values stay private.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

IDENTITY_FIELDS = ("supplier_id", "currency_code")
AMOUNT_FIELDS = (
    "current_amount",
    "overdue_1_30_amount",
    "overdue_31_60_amount",
    "overdue_61_90_amount",
    "overdue_90_plus_amount",
)
COUNT_FIELDS = ("overallocated_invoice_count",)
VALUE_FIELDS = AMOUNT_FIELDS + COUNT_FIELDS
ALLOWED_FIELDS = frozenset(IDENTITY_FIELDS + VALUE_FIELDS)


def _decimal(value: Any, *, field: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{field} must be a finite numeric value")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} must be a finite numeric value") from None
    if not number.is_finite():
        raise ValueError(f"{field} must be finite")
    return number


def _index(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], dict[str, Decimal]]:
    indexed: dict[tuple[str, str], dict[str, Decimal]] = {}
    for position, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise ValueError(f"row {position} must be an object")
        if any(not isinstance(field, str) for field in row) or set(row) - ALLOWED_FIELDS:
            raise ValueError(f"row {position} contains unsupported result fields")
        key_parts: list[str] = []
        for field in IDENTITY_FIELDS:
            value = row.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"row {position} identity field {field} must be a non-empty string"
                )
            if value != value.strip():
                raise ValueError(
                    f"row {position} identity field {field} must not have surrounding whitespace"
                )
            key_parts.append(value)
        key = (key_parts[0], key_parts[1])
        if key in indexed:
            raise ValueError(f"duplicate AP Aging result identity at row {position}")
        values: dict[str, Decimal] = {}
        for field in VALUE_FIELDS:
            if field not in row:
                raise ValueError(f"row {position} is missing required field {field}")
            values[field] = _decimal(row[field], field=field)
        if values["overallocated_invoice_count"] < 0 or values["overallocated_invoice_count"] != values["overallocated_invoice_count"].to_integral_value():
            raise ValueError(
                f"row {position} overallocated_invoice_count must be a non-negative integer"
            )
        indexed[key] = values
    return indexed


def compare_ap_aging_results(
    baseline: Iterable[Mapping[str, Any]],
    candidate: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare supplier/currency identities and every financial bucket/counter exactly."""
    left = _index(baseline)
    right = _index(candidate)
    differences: list[dict[str, str]] = []

    for key in sorted(left.keys() | right.keys()):
        if key not in left or key not in right:
            differences.append({"field": "__row__"})
            continue
        for field in VALUE_FIELDS:
            if left[key][field] != right[key][field]:
                differences.append({"field": field})

    return {
        "equivalent": not differences,
        "baseline_rows": len(left),
        "candidate_rows": len(right),
        "differences": differences,
    }
