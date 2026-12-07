"""Validate provenance before comparing AP Aging benchmark captures.

This module validates operator-supplied capture metadata. It does not discover
or attest database, schema, source-control, fixture, or cache state.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Any

PROVENANCE_FIELDS = (
    "database",
    "postgresql_version",
    "schema_revision",
    "code_revision",
    "organization_id",
    "as_of_date",
    "fixture_revision",
    "cache_protocol",
)
_ALLOWED_PROVENANCE_FIELDS = frozenset(PROVENANCE_FIELDS)
_GIT_REVISION = re.compile(r"^[0-9a-f]{7,64}$")


def validate_capture_provenance(metadata: Mapping[str, Any]) -> dict[str, str]:
    """Return normalized string metadata, rejecting missing or ambiguous values."""
    if not isinstance(metadata, Mapping):
        raise ValueError("capture provenance must be an object")

    fields = tuple(metadata)
    if any(not isinstance(field, str) for field in fields):
        raise ValueError("capture provenance contains unsupported fields")
    unknown_fields = set(fields) - _ALLOWED_PROVENANCE_FIELDS
    if unknown_fields:
        raise ValueError("capture provenance contains unsupported fields")

    validated: dict[str, str] = {}
    for field in PROVENANCE_FIELDS:
        value = metadata.get(field)
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError(
                f"capture provenance field {field} must be a non-empty, trimmed string"
            )
        if field == "as_of_date":
            try:
                parsed_date = date.fromisoformat(value)
            except ValueError:
                raise ValueError(
                    "capture provenance field as_of_date must be a valid ISO date"
                ) from None
            if parsed_date.isoformat() != value:
                raise ValueError(
                    "capture provenance field as_of_date must use canonical ISO format"
                )
        if field == "code_revision" and not _GIT_REVISION.fullmatch(value):
            raise ValueError(
                "capture provenance field code_revision must be a canonical Git revision"
            )
        validated[field] = value
    return validated


def compare_capture_provenance(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> dict[str, Any]:
    """Require exact equality for every declared benchmark comparability field."""
    left = validate_capture_provenance(baseline)
    right = validate_capture_provenance(candidate)
    differences = [
        {
            "field": field,
            # Values may contain tenant or environment identifiers; keep reports redacted.
        }
        for field in PROVENANCE_FIELDS
        if left[field] != right[field]
    ]
    return {
        "comparable": not differences,
        "fields_checked": list(PROVENANCE_FIELDS),
        "differences": differences,
    }
}
