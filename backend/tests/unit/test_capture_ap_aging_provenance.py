from __future__ import annotations

import subprocess
from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.capture_ap_aging_provenance import (
    _REPOSITORY_ROOT,
    collect_capture_provenance,
    read_code_revision,
)


def test_read_code_revision_uses_repository_root_and_timeout() -> None:
    completed = type("Completed", (), {"stdout": "abcdef123456\n"})()
    clean = type("Completed", (), {"stdout": ""})()
    with patch(
        "scripts.capture_ap_aging_provenance.subprocess.run",
        side_effect=[completed, clean],
    ) as run:
        assert read_code_revision() == "abcdef123456"
    assert run.call_count == 2
    assert run.call_args_list[0].args[0] == ["git", "rev-parse", "--verify", "HEAD"]
    assert run.call_args_list[1].args[0] == [
        "git", "status", "--porcelain", "--untracked-files=all"
    ]
    for call in run.call_args_list:
        assert call.kwargs["cwd"] == _REPOSITORY_ROOT
        assert call.kwargs["timeout"] == 10


@pytest.mark.parametrize(
    "status_output",
    [
        " M backend/app.py\n",
        "M  backend/app.py\n",
        "A  backend/new_module.py\n",
        "?? backend/untracked.py\n",
        " D backend/removed.py\n",
        "R  backend/old.py -> backend/new.py\n",
    ],
)
def test_read_code_revision_rejects_every_reported_worktree_change(
    status_output: str,
) -> None:
    revision = type("Completed", (), {"stdout": "abcdef123456\n"})()
    dirty = type("Completed", (), {"stdout": status_output})()
    with patch(
        "scripts.capture_ap_aging_provenance.subprocess.run",
        side_effect=[revision, dirty],
    ):
        with pytest.raises(RuntimeError, match="dirty working tree"):
            read_code_revision()
    assert _REPOSITORY_ROOT == Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    "failure_index,error",
    [
        (0, OSError("git executable unavailable")),
        (0, subprocess.CalledProcessError(128, ["git", "rev-parse"])),
        (0, subprocess.TimeoutExpired(["git", "rev-parse"], 10)),
        (1, subprocess.CalledProcessError(128, ["git", "status"])),
        (1, subprocess.TimeoutExpired(["git", "status"], 10)),
    ],
)
def test_read_code_revision_fails_closed_when_git_cannot_verify_state(
    failure_index: int, error: Exception
) -> None:
    revision = type("Completed", (), {"stdout": "abcdef123456\n"})()
    outcomes = [revision, type("Completed", (), {"stdout": ""})()]
    outcomes[failure_index] = error
    with patch(
        "scripts.capture_ap_aging_provenance.subprocess.run",
        side_effect=outcomes,
    ):
        with pytest.raises(
            RuntimeError, match="Unable to verify the checked-out Git revision"
        ):
            read_code_revision()


@pytest.mark.parametrize("fixture,cache", [(None, "warm"), ("fixture-v1", None), (" ", "warm")])
@pytest.mark.asyncio
async def test_collection_requires_explicit_fixture_and_cache_labels(fixture, cache) -> None:
    connection = AsyncMock()
    with patch.dict("os.environ", {}, clear=True):
        with pytest.raises(RuntimeError, match="required"):
            await collect_capture_provenance(
                connection,
                organization_id="org-benchmark",
                as_of_date=date(2026, 12, 6),
                fixture_revision=fixture,
                cache_protocol=cache,
            )
    connection.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_collection_reads_database_and_alembic_revision_from_postgres() -> None:
    first = MagicMock()
    first.one.return_value = ("fip_benchmark", "PostgreSQL 17.2")
    second = MagicMock()
    second.scalar_one.return_value = "migration_abc"
    connection = AsyncMock()
    connection.execute.side_effect = [first, second]
    with patch(
        "scripts.capture_ap_aging_provenance.read_code_revision",
        return_value="abcdef123456",
    ):
        result = await collect_capture_provenance(
            connection,
            organization_id="org-benchmark",
            as_of_date=date(2026, 12, 6),
            fixture_revision="approved-fixture-revision",
            cache_protocol="warm-cache",
        )
    assert result == {
        "database": "fip_benchmark",
        "postgresql_version": "PostgreSQL 17.2",
        "schema_revision": "migration_abc",
        "code_revision": "abcdef123456",
        "organization_id": "org-benchmark",
        "as_of_date": "2026-12-06",
        "fixture_revision": "approved-fixture-revision",
        "cache_protocol": "warm-cache",
    }


@pytest.mark.parametrize(
    "database,server_version,schema_revision",
    [
        (None, "PostgreSQL 17.2", "migration_abc"),
        (" ", "PostgreSQL 17.2", "migration_abc"),
        ("fip_benchmark", None, "migration_abc"),
        ("fip_benchmark", 17, "migration_abc"),
        ("fip_benchmark", "PostgreSQL 17.2", None),
        ("fip_benchmark", "PostgreSQL 17.2", ""),
    ],
)
@pytest.mark.asyncio
async def test_collection_rejects_malformed_authoritative_values(
    database, server_version, schema_revision
) -> None:
    first = MagicMock()
    first.one.return_value = (database, server_version)
    second = MagicMock()
    second.scalar_one.return_value = schema_revision
    connection = AsyncMock()
    connection.execute.side_effect = [first, second]

    with pytest.raises(RuntimeError, match="valid"):
        await collect_capture_provenance(
            connection,
            organization_id="org-benchmark",
            as_of_date=date(2026, 12, 6),
            fixture_revision="approved-fixture-revision",
            cache_protocol="warm-cache",
        )


@pytest.mark.asyncio
async def test_collection_rejects_datetime_as_reference_date_before_database_access() -> None:
    connection = AsyncMock()
    with pytest.raises(RuntimeError, match="date-only"):
        await collect_capture_provenance(
            connection,
            organization_id="org-benchmark",
            as_of_date=datetime(2026, 12, 6, 12, 0),
            fixture_revision="approved-fixture-revision",
            cache_protocol="warm-cache",
        )
    connection.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "database,server_version,schema_revision",
    [
        ("fip_benchmark", " PostgreSQL 17.2", "migration_abc"),
        ("fip_benchmark", "PostgreSQL 17.2 ", "migration_abc"),
        ("fip_benchmark", "PostgreSQL 17.2", " migration_abc"),
        ("fip_benchmark", "PostgreSQL 17.2", "migration_abc "),
    ],
)
@pytest.mark.asyncio
async def test_collection_rejects_whitespace_padded_authority_values(
    database, server_version, schema_revision
) -> None:
    first = MagicMock()
    first.one.return_value = (database, server_version)
    second = MagicMock()
    second.scalar_one.return_value = schema_revision
    connection = AsyncMock()
    connection.execute.side_effect = [first, second]

    with pytest.raises(RuntimeError, match="valid"):
        await collect_capture_provenance(
            connection,
            organization_id="org-benchmark",
            as_of_date=date(2026, 12, 6),
            fixture_revision="approved-fixture-revision",
            cache_protocol="warm-cache",
        )


@pytest.mark.parametrize("organization_id", [None, "", " ", " org-benchmark"])
@pytest.mark.asyncio
async def test_collection_rejects_invalid_organization_before_database_access(
    organization_id,
) -> None:
    connection = AsyncMock()
    with pytest.raises(RuntimeError, match="organization"):
        await collect_capture_provenance(
            connection,
            organization_id=organization_id,
            as_of_date=date(2026, 12, 6),
            fixture_revision="approved-fixture-revision",
            cache_protocol="warm-cache",
        )
    connection.execute.assert_not_awaited()


@pytest.mark.parametrize("stdout", ["", "not-a-git-sha", "g" * 40, "a" * 6])
def test_read_code_revision_rejects_invalid_git_output(stdout) -> None:
    completed = type("Completed", (), {"stdout": stdout})()
    with patch(
        "scripts.capture_ap_aging_provenance.subprocess.run",
        return_value=completed,
    ):
        with pytest.raises(RuntimeError, match="valid checked-out Git revision"):
            read_code_revision()
