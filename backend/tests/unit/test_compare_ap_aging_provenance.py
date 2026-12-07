from __future__ import annotations

from collections.abc import Mapping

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
        "code_revision": "0123456789abcdef0123456789abcdef01234567",
        "organization_id": "benchmark-organization",
        "as_of_date": "2026-12-06",
        "fixture_revision": "approved-fixture-revision",
        "cache_protocol": "warm-cache",
    }
    return {**values, **overrides}


class _UnhashableKeyMapping(Mapping):
    """Adversarial Mapping implementation yielding a non-hashable key."""

    def __init__(self, values):
        self._values = values

    def __getitem__(self, key):
        return self._values[key]

    def __iter__(self):
        yield from self._values
        yield []

    def __len__(self):
        return len(self._values) + 1


def test_identical_provenance_is_comparable() -> None:
    result = compare_capture_provenance(metadata(), metadata())
    assert result["comparable"] is True
    assert result["differences"] == []
    assert result["fields_checked"] == list(PROVENANCE_FIELDS)


@pytest.mark.parametrize("field", PROVENANCE_FIELDS)
def test_any_provenance_drift_blocks_comparison(field: str) -> None:
    changed_values = {
        "code_revision": "f" * 40,
        "as_of_date": "2026-12-07",
    }
    changed_value = changed_values.get(field, "different-value")
    result = compare_capture_provenance(
        metadata(),
        metadata(**{field: changed_value}),
    )
    assert result["comparable"] is False
    assert [item["field"] for item in result["differences"]] == [field]


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", " value", "value ", 17],
)
def test_provenance_rejects_missing_or_ambiguous_values(value) -> None:
    with pytest.raises(ValueError, match="capture provenance field"):
        validate_capture_provenance(metadata(schema_revision=value))


@pytest.mark.parametrize(
    "value",
    ["2026-13-01", "2026-02-30", "06/12/2026", "2026-6-2", "2026-12-06T00:00:00"],
)
def test_provenance_rejects_invalid_or_noncanonical_as_of_dates(value: str) -> None:
    with pytest.raises(ValueError, match="as_of_date"):
        validate_capture_provenance(metadata(as_of_date=value))


@pytest.mark.parametrize(
    "value",
    ["", "abcdef", "g" * 40, "A" * 40, "0" * 6, "0" * 65, " 0" * 20],
)
def test_provenance_rejects_noncanonical_code_revisions(value: str) -> None:
    with pytest.raises(ValueError, match="code_revision"):
        validate_capture_provenance(metadata(code_revision=value))


@pytest.mark.parametrize("length", [7, 12, 40, 64])
def test_provenance_accepts_lowercase_hex_git_revisions(length: int) -> None:
    assert validate_capture_provenance(
        metadata(code_revision="a" * length)
    )["code_revision"] == "a" * length


@pytest.mark.parametrize(
    "extra",
    [
        {"fixture_checksum": "sha256:example"},
        {"database_password": "must-not-enter-provenance"},
        {1: "non-string-key"},
    ],
)
def test_provenance_rejects_unknown_or_non_string_fields(extra) -> None:
    supplied = {**metadata(), **extra}
    with pytest.raises(ValueError, match="unsupported fields"):
        validate_capture_provenance(supplied)


def test_provenance_rejects_unhashable_mapping_keys_without_type_error() -> None:
    supplied = _UnhashableKeyMapping(metadata())
    with pytest.raises(ValueError, match="unsupported fields"):
        validate_capture_provenance(supplied)


def test_provenance_requires_an_object() -> None:
    with pytest.raises(ValueError, match="must be an object"):
        validate_capture_provenance(None)


def test_provenance_differences_do_not_disclose_values() -> None:
    baseline = metadata(organization_id="tenant-secret-a")
    candidate = metadata(organization_id="tenant-secret-b")

    result = compare_capture_provenance(baseline, candidate)

    assert result["comparable"] is False
    assert result["differences"] == [{"field": "organization_id"}]
    assert "tenant-secret-a" not in repr(result)
    assert "tenant-secret-b" not in repr(result)
