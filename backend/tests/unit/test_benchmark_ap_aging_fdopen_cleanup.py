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
