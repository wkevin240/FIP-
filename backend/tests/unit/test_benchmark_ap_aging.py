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
    validate_connected_benchmark_database,
    validate_read_only_transaction_status,
    write_private_json,
    main,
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

    payload: dict[str, object] = {}
    payload["self"] = payload

    with pytest.raises(ValueError, match="Circular reference detected"):
        write_private_json(target, payload)

    assert not target.exists()


def test_plan_artifact_is_not_visible_until_fully_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    target = tmp_path / "atomic-plan.json"
    real_link = os.link
    observed: dict[str, object] = {}

    def inspect_before_publish(source, destination, *args, **kwargs):
        temporary = Path(source)
        observed["temporary_content"] = temporary.read_text(encoding="utf-8")
        observed["destination_absent"] = not Path(destination).exists()
        return real_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(benchmark_module.os, "link", inspect_before_publish)
    write_private_json(target, {"complete": True})

    assert observed["destination_absent"] is True
    assert '"complete": true' in str(observed["temporary_content"])
    assert target.read_text(encoding="utf-8").endswith("\n")
    assert list(tmp_path.iterdir()) == [target]


def test_plan_artifact_link_failure_preserves_existing_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    target = tmp_path / "existing-atomic-plan.json"
    target.write_text("preserve-me", encoding="utf-8")
    with pytest.raises(FileExistsError):
        write_private_json(target, {"replacement": True})

    assert target.read_text(encoding="utf-8") == "preserve-me"
    assert list(tmp_path.iterdir()) == [target]


def test_plan_artifact_partial_write_failure_removes_created_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    target = tmp_path / "partial-plan.json"
    real_fdopen = os.fdopen

    class FailingStream:
        def __init__(self, descriptor: int) -> None:
            self.stream = real_fdopen(descriptor, "w", encoding="utf-8")

        def __enter__(self) -> "FailingStream":
            return self

        def __exit__(self, exc_type, exc, traceback) -> None:
            self.stream.close()

        def write(self, value: str) -> int:
            self.stream.write(value[:8])
            self.stream.flush()
            raise OSError("simulated storage failure")

    monkeypatch.setattr(
        benchmark_module.os,
        "fdopen",
        lambda descriptor, *args, **kwargs: FailingStream(descriptor),
    )

    with pytest.raises(OSError, match="simulated storage failure"):
        write_private_json(target, {"plan": [{"Node Type": "Seq Scan"}]})

    assert not target.exists()


def test_plan_artifact_fsyncs_parent_directory_after_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    target = tmp_path / "durable-plan.json"
    observed: list[tuple[bool, bool]] = []

    def verify_directory_sync(directory: Path) -> None:
        observed.append((target.is_file(), not list(tmp_path.glob(".*.tmp"))))
        assert directory == tmp_path
        assert target.read_text(encoding="utf-8").endswith("\n")

    monkeypatch.setattr(benchmark_module, "_fsync_directory", verify_directory_sync)
    write_private_json(target, {"complete": True})

    # First sync persists publication while the temporary hard-link still exists;
    # second sync persists removal of that temporary directory entry.
    assert observed == [(True, False), (True, True)]


def test_plan_artifact_reports_directory_fsync_failure_after_atomic_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    target = tmp_path / "directory-sync-failure.json"

    def fail_directory_sync(directory: Path) -> None:
        raise OSError("simulated directory fsync failure")

    monkeypatch.setattr(benchmark_module, "_fsync_directory", fail_directory_sync)

    with pytest.raises(OSError, match="directory fsync failure"):
        write_private_json(target, {"complete": True})

    # The link operation already published a complete file. The exception
    # means crash durability could not be confirmed; it is not a partial file.
    assert target.read_text(encoding="utf-8").endswith("\n")
    assert '"complete": true' in target.read_text(encoding="utf-8")



def test_directory_fsync_closes_descriptor_when_fsync_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    opened: list[tuple[Path, int]] = []
    closed: list[int] = []

    def fake_open(path, flags):
        opened.append((Path(path), flags))
        return 731

    def fail_fsync(descriptor: int) -> None:
        assert descriptor == 731
        raise OSError("simulated directory fsync failure")

    monkeypatch.setattr(benchmark_module.os, "open", fake_open)
    monkeypatch.setattr(benchmark_module.os, "fsync", fail_fsync)
    monkeypatch.setattr(benchmark_module.os, "close", closed.append)

    with pytest.raises(OSError, match="directory fsync failure"):
        benchmark_module._fsync_directory(tmp_path)

    assert opened and opened[0][0] == tmp_path
    assert closed == [731]


def test_directory_fsync_is_skipped_on_non_posix_platforms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    monkeypatch.setattr(benchmark_module.os, "name", "nt")
    monkeypatch.setattr(
        benchmark_module.os,
        "open",
        lambda *args, **kwargs: pytest.fail("directory must not be opened on non-POSIX"),
    )

    benchmark_module._fsync_directory(tmp_path)



def test_benchmark_cli_requires_private_output_before_any_database_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark_ap_aging",
            "--organization-id",
            "org-under-test",
            "--as-of-date",
            "2026-12-08",
        ],
    )

    with pytest.raises(SystemExit) as exc_info:
        main()

    assert exc_info.value.code == 2


def test_plan_artifact_file_fsync_failure_does_not_publish_or_leave_temporary_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    target = tmp_path / "file-fsync-failure.json"

    def fail_fsync(descriptor: int) -> None:
        raise OSError("simulated file fsync failure")

    monkeypatch.setattr(benchmark_module.os, "fsync", fail_fsync)

    with pytest.raises(OSError, match="file fsync failure"):
        write_private_json(target, {"complete": True})

    assert not target.exists()
    assert list(tmp_path.iterdir()) == []



def test_plan_artifact_cleanup_failure_does_not_mask_primary_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    target = tmp_path / "cleanup-after-write-failure.json"
    real_fdopen = os.fdopen

    class FailingStream:
        def __init__(self, descriptor: int) -> None:
            self.stream = real_fdopen(descriptor, "w", encoding="utf-8")

        def __enter__(self) -> "FailingStream":
            return self

        def __exit__(self, exc_type, exc, traceback) -> None:
            self.stream.close()

        def write(self, value: str) -> int:
            raise OSError("primary write failure")

    def fail_temporary_unlink(path: Path, *args, **kwargs) -> None:
        if path.name != target.name:
            raise PermissionError("secondary cleanup failure")
        return original_unlink(path, *args, **kwargs)

    original_unlink = Path.unlink
    monkeypatch.setattr(benchmark_module.os, "fdopen", lambda descriptor, *args, **kwargs: FailingStream(descriptor))
    monkeypatch.setattr(Path, "unlink", fail_temporary_unlink)

    with pytest.raises(OSError, match="primary write failure") as exc_info:
        write_private_json(target, {"complete": True})

    assert any("secondary cleanup failure" in note for note in exc_info.value.__notes__)
    assert not target.exists()
    # Cleanup was denied by the simulated filesystem error; the remaining
    # private temporary file is visible to the test rather than hidden.
    leftovers = list(tmp_path.iterdir())
    assert len(leftovers) == 1
    assert leftovers[0].name.startswith(f".{target.name}.")


def test_plan_artifact_cleanup_failure_after_publish_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    target = tmp_path / "cleanup-after-publish.json"
    original_unlink = Path.unlink

    def fail_temporary_unlink(path: Path, *args, **kwargs) -> None:
        if path.name != target.name:
            raise PermissionError("temporary cleanup denied")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_temporary_unlink)

    with pytest.raises(PermissionError, match="temporary cleanup denied"):
        write_private_json(target, {"complete": True})

    assert target.is_file()
    assert '"complete": true' in target.read_text(encoding="utf-8")
    leftovers = list(tmp_path.iterdir())
    assert len(leftovers) == 2



def test_directory_fsync_failure_is_not_masked_by_close_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    def fail_fsync(descriptor: int) -> None:
        raise OSError("primary directory fsync failure")

    def fail_close(descriptor: int) -> None:
        raise OSError("secondary descriptor close failure")

    monkeypatch.setattr(benchmark_module.os, "open", lambda *args, **kwargs: 73)
    monkeypatch.setattr(benchmark_module.os, "fsync", fail_fsync)
    monkeypatch.setattr(benchmark_module.os, "close", fail_close)

    with pytest.raises(OSError, match="primary directory fsync failure") as exc_info:
        benchmark_module._fsync_directory(tmp_path)

    assert any(
        "secondary descriptor close failure" in note
        for note in exc_info.value.__notes__
    )


def test_directory_descriptor_close_failure_after_sync_is_reported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scripts.benchmark_ap_aging as benchmark_module

    monkeypatch.setattr(benchmark_module.os, "open", lambda *args, **kwargs: 73)
    monkeypatch.setattr(benchmark_module.os, "fsync", lambda descriptor: None)

    def fail_close(descriptor: int) -> None:
        raise OSError("directory descriptor close failure")

    monkeypatch.setattr(benchmark_module.os, "close", fail_close)

    with pytest.raises(OSError, match="directory descriptor close failure"):
        benchmark_module._fsync_directory(tmp_path)
