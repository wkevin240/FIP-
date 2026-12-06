from __future__ import annotations

import os
import stat
import sys
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import literal, select

# The CLI lives under backend/scripts, while CI invokes pytest from the
# repository root. Add the backend root explicitly so the same module is
# importable in both the CLI and test execution contexts.
BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts.benchmark_ap_aging import (  # noqa: E402
    benchmark_url,
    build_parameterized_explain,
    validate_benchmark_database_name,
    validate_capture_provenance_consistency,
    validate_connected_benchmark_database,
    validate_read_only_transaction_status,
    write_private_json,
)


def test_benchmark_database_name_accepts_explicit_benchmark_suffixes() -> None:
    assert validate_benchmark_database_name("fip_perf_benchmark") == "fip_perf_benchmark"
    assert validate_benchmark_database_name("fip_bench") == "fip_bench"


@pytest.mark.parametrize("database", [None, "", "fip", "fip_production", "benchmark_fip"])
def test_benchmark_database_name_rejects_non_benchmark_targets(database: str | None) -> None:
    with pytest.raises(RuntimeError, match="must end with"):
        validate_benchmark_database_name(database)


def test_connected_benchmark_database_accepts_exact_configured_target() -> None:
    assert validate_connected_benchmark_database(
        "fip_perf_benchmark",
        "fip_perf_benchmark",
    ) == "fip_perf_benchmark"


def test_connected_benchmark_database_rejects_routed_to_different_database() -> None:
    with pytest.raises(RuntimeError, match="does not match"):
        validate_connected_benchmark_database(
            "fip_perf_benchmark",
            "another_benchmark",
        )


def test_connected_benchmark_database_rejects_non_benchmark_server_identity() -> None:
    with pytest.raises(RuntimeError, match="must end with"):
        validate_connected_benchmark_database(
            "fip_perf_benchmark",
            "fip_production",
        )


def test_benchmark_url_requires_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FIP_ALLOW_AP_AGING_BENCHMARK", raising=False)
    monkeypatch.setenv(
        "FIP_AP_AGING_BENCHMARK_DATABASE_URL",
        "postgresql+asyncpg://user:secret@localhost/fip_benchmark",
    )
    with pytest.raises(RuntimeError, match="FIP_ALLOW_AP_AGING_BENCHMARK"):
        benchmark_url()


def test_benchmark_url_rejects_non_benchmark_database(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIP_ALLOW_AP_AGING_BENCHMARK", "YES")
    monkeypatch.setenv(
        "FIP_AP_AGING_BENCHMARK_DATABASE_URL",
        "postgresql+asyncpg://user:secret@localhost/fip_production",
    )
    with pytest.raises(RuntimeError, match="must end with"):
        benchmark_url()


def test_read_only_transaction_status_accepts_postgresql_confirmation() -> None:
    assert validate_read_only_transaction_status("on") == "on"


def test_read_only_transaction_status_rejects_unconfirmed_or_writable_transaction() -> None:
    for status in (None, "off", "true"):
        with pytest.raises(RuntimeError, match="read-only transaction"):
            validate_read_only_transaction_status(status)


def test_explain_keeps_bound_values_out_of_sql_text() -> None:
    tenant_identifier = "tenant-secret-must-not-be-in-artifact"
    statement = select(literal(tenant_identifier).label("tenant_value")).where(
        literal(date(2026, 12, 6)) == date(2026, 12, 6)
    )

    explain_statement, parameters = build_parameterized_explain(statement)

    assert tenant_identifier not in str(explain_statement)
    assert tenant_identifier in parameters.values()
    assert "EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS, VERBOSE, FORMAT JSON)" in str(
        explain_statement
    )


def test_plan_artifact_is_created_with_owner_only_permissions(tmp_path: Path) -> None:
    target = tmp_path / "plan.json"

    write_private_json(target, {"plan": [{"Node Type": "Seq Scan"}]})

    assert target.read_text(encoding="utf-8").endswith("\n")
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_plan_artifact_refuses_to_overwrite_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "existing-plan.json"
    target.write_text("preserve-me", encoding="utf-8")

    with pytest.raises(FileExistsError):
        write_private_json(target, {"plan": []})

    assert target.read_text(encoding="utf-8") == "preserve-me"


def test_plan_artifact_serialization_failure_does_not_create_file(tmp_path: Path) -> None:
    target = tmp_path / "invalid-plan.json"

    cyclic_payload: dict[str, object] = {"plan": []}
    cyclic_payload["self"] = cyclic_payload

    # default=str handles unsupported leaves; a recursive container is a
    # genuine JSON serialization failure.
    with pytest.raises(ValueError, match="Circular reference"):
        write_private_json(target, cyclic_payload)

    assert not target.exists()


def test_benchmark_cli_requires_private_output_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from scripts.benchmark_ap_aging import main

    monkeypatch.setattr(
        "sys.argv",
        ["benchmark_ap_aging.py", "--organization-id", "org", "--as-of-date", "2026-12-06"],
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2


@pytest.mark.parametrize(
    "field,override",
    [
        ("database", "other_benchmark"),
        ("postgresql_version", "PostgreSQL 16"),
        ("organization_id", "other-org"),
        ("as_of_date", "2026-12-05"),
    ],
)
def test_capture_provenance_rejects_conflicting_runtime_facts(field, override) -> None:
    provenance = {
        "database": "fip_benchmark",
        "postgresql_version": "PostgreSQL 17.2",
        "schema_revision": "migration_abc",
        "code_revision": "abcdef1234567",
        "organization_id": "org-benchmark",
        "as_of_date": "2026-12-06",
        "fixture_revision": "fixture-revision-1",
        "cache_protocol": "warm-cache-v1",
    }
    provenance[field] = override

    with pytest.raises(RuntimeError, match=field):
        validate_capture_provenance_consistency(
            provenance,
            database="fip_benchmark",
            postgresql_version="PostgreSQL 17.2",
            organization_id="org-benchmark",
            as_of_date=date(2026, 12, 6),
        )


def test_capture_provenance_accepts_matching_runtime_facts() -> None:
    validate_capture_provenance_consistency(
        {
        "database": "fip_benchmark",
        "postgresql_version": "PostgreSQL 17.2",
        "schema_revision": "migration_abc",
        "code_revision": "abcdef1234567",
        "organization_id": "org-benchmark",
        "as_of_date": "2026-12-06",
        "fixture_revision": "fixture-revision-1",
        "cache_protocol": "warm-cache-v1",
    },
        database="fip_benchmark",
        postgresql_version="PostgreSQL 17.2",
        organization_id="org-benchmark",
        as_of_date=date(2026, 12, 6),
    )


@pytest.mark.parametrize(
    "field",
    ["schema_revision", "code_revision", "fixture_revision", "cache_protocol"],
)
def test_capture_provenance_rejects_missing_non_runtime_metadata(field) -> None:
    provenance = {
        "database": "fip_benchmark",
        "postgresql_version": "PostgreSQL 17.2",
        "schema_revision": "migration_abc",
        "code_revision": "abcdef1234567",
        "organization_id": "org-benchmark",
        "as_of_date": "2026-12-06",
        "fixture_revision": "fixture-revision-1",
        "cache_protocol": "warm-cache-v1",
    }
    provenance.pop(field)

    with pytest.raises(RuntimeError, match="incomplete or malformed"):
        validate_capture_provenance_consistency(
            provenance,
            database="fip_benchmark",
            postgresql_version="PostgreSQL 17.2",
            organization_id="org-benchmark",
            as_of_date=date(2026, 12, 6),
        )


@pytest.mark.parametrize("value", [None, "", " padded "])
def test_capture_provenance_rejects_malformed_non_runtime_metadata(value) -> None:
    provenance = {
        "database": "fip_benchmark",
        "postgresql_version": "PostgreSQL 17.2",
        "schema_revision": "migration_abc",
        "code_revision": "abcdef1234567",
        "organization_id": "org-benchmark",
        "as_of_date": "2026-12-06",
        "fixture_revision": "fixture-revision-1",
        "cache_protocol": "warm-cache-v1",
    }
    provenance["fixture_revision"] = value

    with pytest.raises(RuntimeError, match="incomplete or malformed"):
        validate_capture_provenance_consistency(
            provenance,
            database="fip_benchmark",
            postgresql_version="PostgreSQL 17.2",
            organization_id="org-benchmark",
            as_of_date=date(2026, 12, 6),
        )
