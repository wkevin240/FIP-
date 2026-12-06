"""Collect AP Aging benchmark provenance from runtime authorities.

Fixture and cache labels remain explicit operator inputs; this module does not
pretend to attest them. Missing authorities fail closed.
"""
from __future__ import annotations

import os
import re
import subprocess
from datetime import date
from typing import Any

from sqlalchemy import text

_REVISION = re.compile(r"^[0-9a-f]{7,64}$")


def read_code_revision() -> str:
    """Read the checked-out Git commit; never accept a manually typed revision."""
    completed = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    revision = completed.stdout.strip().lower()
    if not _REVISION.fullmatch(revision):
        raise RuntimeError("Unable to establish a valid checked-out Git revision.")
    return revision


def _required_label(name: str, explicit: str | None, environment_name: str) -> str:
    value = explicit if explicit is not None else os.getenv(environment_name)
    if not isinstance(value, str) or not value or value != value.strip():
        raise RuntimeError(f"An explicit, trimmed {name} is required.")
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

    database, server_version = (
        await connection.execute(
            text("SELECT current_database(), version()")
        )
    ).one()
    schema_revision = (
        await connection.execute(text("SELECT version_num FROM alembic_version"))
    ).scalar_one()

    return {
        "database": str(database),
        "postgresql_version": str(server_version),
        "schema_revision": str(schema_revision),
        "code_revision": read_code_revision(),
        "organization_id": organization_id,
        "as_of_date": as_of_date.isoformat(),
        "fixture_revision": fixture,
        "cache_protocol": cache,
    }
