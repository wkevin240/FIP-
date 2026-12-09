from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import scripts.benchmark_ap_aging as benchmark_module  # noqa: E402


def test_fdopen_failure_is_not_masked_by_descriptor_close_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "fdopen-failure.json"

    def fail_fdopen(*args, **kwargs):
        raise OSError("primary stream setup failure")

    def fail_close(descriptor: int) -> None:
        raise OSError("secondary descriptor close failure")

    monkeypatch.setattr(benchmark_module.os, "fdopen", fail_fdopen)
    monkeypatch.setattr(benchmark_module.os, "close", fail_close)

    with pytest.raises(OSError, match="primary stream setup failure") as exc_info:
        benchmark_module.write_private_json(target, {"must_not_publish": True})

    assert any(
        "secondary descriptor close failure" in note
        for note in exc_info.value.__notes__
    )
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []


def test_fdopen_failure_closes_descriptor_and_preserves_primary_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "fdopen-close.json"
    closed_descriptors: list[int] = []
    original_close = os.close
    original_mkstemp = benchmark_module.tempfile.mkstemp
    owned_descriptor: int | None = None
    owned_descriptor_open = False

    def tracked_mkstemp(*args, **kwargs):
        nonlocal owned_descriptor, owned_descriptor_open
        descriptor, name = original_mkstemp(*args, **kwargs)
        owned_descriptor = descriptor
        owned_descriptor_open = True
        return descriptor, name

    def fail_fdopen(*args, **kwargs):
        raise OSError("primary stream setup failure")

    def record_close(descriptor: int) -> None:
        nonlocal owned_descriptor_open
        # File descriptor numbers are reusable. Count only the close that
        # releases the mkstemp descriptor, not a later directory fd that
        # happens to receive the same integer.
        if descriptor == owned_descriptor and owned_descriptor_open:
            closed_descriptors.append(descriptor)
            owned_descriptor_open = False
        original_close(descriptor)

    monkeypatch.setattr(benchmark_module.tempfile, "mkstemp", tracked_mkstemp)
    monkeypatch.setattr(benchmark_module.os, "fdopen", fail_fdopen)
    monkeypatch.setattr(benchmark_module.os, "close", record_close)

    with pytest.raises(OSError, match="primary stream setup failure") as exc_info:
        benchmark_module.write_private_json(target, {"must_not_publish": True})

    assert closed_descriptors == [owned_descriptor]
    assert getattr(exc_info.value, "__notes__", []) == []
    assert not target.exists()
    assert list(tmp_path.iterdir()) == []
