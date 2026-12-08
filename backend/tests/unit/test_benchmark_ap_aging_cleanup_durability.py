from __future__ import annotations

from pathlib import Path
import sys

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts import benchmark_ap_aging


def test_artifact_cleanup_directory_entry_is_synced_after_temp_name_removal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "durable-cleanup.json"
    sync_observations: list[tuple[bool, bool]] = []

    def observe_sync(directory: Path) -> None:
        assert directory == tmp_path
        sync_observations.append((target.exists(), len(list(tmp_path.glob(".*.tmp"))) == 0))

    monkeypatch.setattr(benchmark_ap_aging, "_fsync_directory", observe_sync)

    benchmark_ap_aging.write_private_json(target, {"complete": True})

    assert sync_observations == [(True, False), (True, True)]
    assert target.is_file()
    assert list(tmp_path.iterdir()) == [target]


def test_artifact_reports_cleanup_sync_failure_after_complete_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "cleanup-sync-failure.json"
    calls = 0

    def fail_second_sync(directory: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("temporary-name directory sync failed")

    monkeypatch.setattr(benchmark_ap_aging, "_fsync_directory", fail_second_sync)

    with pytest.raises(OSError, match="temporary-name directory sync failed"):
        benchmark_ap_aging.write_private_json(target, {"complete": True})

    assert calls == 2
    assert target.is_file()
    assert target.read_text(encoding="utf-8").endswith("\n")
    assert list(tmp_path.iterdir()) == [target]


def test_cleanup_sync_failure_does_not_mask_primary_publication_sync_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "primary-sync-failure.json"
    calls = 0

    def fail_both_syncs(directory: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("primary publication sync failed")
        raise OSError("secondary cleanup sync failed")

    monkeypatch.setattr(benchmark_ap_aging, "_fsync_directory", fail_both_syncs)

    with pytest.raises(OSError, match="primary publication sync failed") as exc_info:
        benchmark_ap_aging.write_private_json(target, {"complete": True})

    assert calls == 2
    assert any("secondary cleanup sync failed" in note for note in exc_info.value.__notes__)
    assert target.is_file()
    assert list(tmp_path.iterdir()) == [target]
