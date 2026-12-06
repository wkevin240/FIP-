from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts.capture_ap_aging_provenance import (
    collect_capture_provenance,
    read_code_revision,
)


def test_read_code_revision_uses_checked_out_git_commit() -> None:
    completed = type("Completed", (), {"stdout": "abcdef123456\n"})()
    with patch(
        "scripts.capture_ap_aging_provenance.subprocess.run",
        return_value=completed,
    ) as run:
        assert read_code_revision() == "abcdef123456"
    run.assert_called_once()
    assert run.call_args.args[0] == ["git", "rev-parse", "--verify", "HEAD"]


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
