"""Collect AP Aging benchmark provenance from runtime authorities.

Fixture and cache labels remain explicit operator inputs; this module does not
pretend to attest them. Missing or malformed authorities fail closed.
"""
from __future__ import annotations

import os
import re
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import text

_REVISION = re.compile(r"^[0-9a-f]{7,64}$")
_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def read_code_revision() -> str:
    """Read HEAD from this checkout, requiring Git checks to complete reliably."""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            cwd=_REPOSITORY_ROOT,
            timeout=10,
        )
        revision = completed.stdout.strip().lower()
        if not _REVISION.fullmatch(revision):
            raise RuntimeError("Unable to establish a valid checked-out Git revision.")

        status = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=all"],
            check=True,
            capture_output=True,
            text=True,
            cwd=_REPOSITORY_ROOT,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError(
            "Unable to verify the checked-out Git revision and working-tree state."
        ) from None

    if status.stdout:
        raise RuntimeError(
            "Cannot attest benchmark code revision from a dirty working tree."
        )
    return revision


def _required_label(name: str, explicit: str | None, environment_name: str) -> str:
    value = explicit if explicit is not None else os.getenv(environment_name)
    if not isinstance(value, str) or not value or value != value.strip():
        raise RuntimeError(f"An explicit, trimmed {name} is required.")
    return value


def _authoritative_text(name: str, value: Any) -> str:
    """Reject NULL, non-text, empty, or padded values returned by an authority."""
    if not isinstance(value, str) or not value or value != value.strip():
        raise RuntimeError(f"Unable to establish a valid {name} from its authority.")
    return value


async def collect_capture_provenance(
    connection: Any,
    *,
    organization_id: str,
    as_of_date: date,
    fixture_revision: str | None = None,
    cache_protocol: str | None = None,
) -> dict[str, str]:
    """Validate operator inputs before I/O, then collect authoritative runtime facts."""
    fixture = _required_label(
        "fixture revision", fixture_revision, "FIP_AP_AGING_FIXTURE_REVISION"
    )
    cache = _required_label(
        "cache protocol", cache_protocol, "FIP_AP_AGING_CACHE_PROTOCOL"
    )
    if (
        not isinstance(organization_id, str)
        or not organization_id
        or organization_id != organization_id.strip()
    ):
        raise RuntimeError("A non-empty, trimmed organization identifier is required.")
    if not isinstance(as_of_date, date) or isinstance(as_of_date, datetime):
        raise RuntimeError("A date-only AP Aging reference date is required.")

    database, server_version = (
        await connection.execute(text("SELECT current_database(), version()"))
    ).one()
    schema_revision = (
        await connection.execute(text("SELECT version_num FROM alembic_version"))
    ).scalar_one()

    return {
        "database": _authoritative_text("database name", database),
        "postgresql_version": _authoritative_text("PostgreSQL version", server_version),
        "schema_revision": _authoritative_text("Alembic schema revision", schema_revision),
        "code_revision": read_code_revision(),
        "organization_id": organization_id,
        "as_of_date": as_of_date.isoformat(),
        "fixture_revision": fixture,
        "cache_protocol": cache,
    }
