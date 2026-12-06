from __future__ import annotations

import pytest

from scripts.compare_ap_aging_provenance import (
    PROVENANCE_FIELDS,
    compare_capture_provenance,
    validate_capture_provenance,
)


def metadata(**overrides):
    values = {
        "database": "fip_perf_benchmark",
        "postgresql_version": "PostgreSQL 17.2",
        "schema_revision": "schema-revision-sha",
        "code_revision": "application-commit-sha",
        "organization_id": "benchmark-organization",
        "as_of_date": "2026-12-06",
        "fixture_revision": "approved-fixture-revision",
        "cache_protocol": "warm-cache",
    }
    return {**values, **overrides}


def test_identical_provenance_is_comparable() -> None:
    result = compare_capture_provenance(metadata(), metadata())
    assert result["comparable"] is True
    assert result["differences"] == []
    assert result["fields_checked"] == list(PROVENANCE_FIELDS)


@pytest.mark.parametrize("field", PROVENANCE_FIELDS)
def test_any_provenance_drift_blocks_comparison(field: str) -> None:
    result = compare_capture_provenance(
        metadata(),
        metadata(**{field: "different-value"}),
    )
    assert result["comparable"] is False
    assert [item["field"] for item in result["differences"]] == [field]


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", " value", "value " , 17],
)
def test_provenance_rejects_missing_or_ambiguous_values(value) -> None:
    with pytest.raises(ValueError, match="capture provenance field"):
        validate_capture_provenance(metadata(schema_revision=value))


def test_provenance_requires_an_object() -> None:
    with pytest.raises(ValueError, match="must be an object"):
        validate_capture_provenance(None)
