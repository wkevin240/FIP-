"""CLI exit-policy tests for the PostgreSQL runtime preflight."""

import json

from app.db import runtime_role_preflight


def _report(status: str, *, critical: int = 0, warnings: int = 0) -> dict:
    return {
        "status": status,
        "expected_role": "fip_user",
        "database": {"name": "fip_db", "current_role": "fip_user"},
        "summary": {"critical": critical, "warnings": warnings},
        "findings": [],
    }


def _stub_report(monkeypatch, report: dict) -> None:
    async def fake_run_preflight() -> dict:
        return report

    monkeypatch.setattr(runtime_role_preflight, "run_preflight", fake_run_preflight)


def test_default_mode_reports_but_does_not_block_warnings(monkeypatch, capsys) -> None:
    report = _report("PASS_WITH_WARNINGS", warnings=1)
    _stub_report(monkeypatch, report)

    exit_code = runtime_role_preflight.main(["--format", "json"])
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert output["status"] == "PASS_WITH_WARNINGS"
    assert output["summary"]["warnings"] == 1


def test_strict_mode_blocks_any_warning(monkeypatch, capsys) -> None:
    report = _report("PASS_WITH_WARNINGS", warnings=1)
    _stub_report(monkeypatch, report)

    exit_code = runtime_role_preflight.main(["--format", "json", "--strict"])
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert output["status"] == "PASS_WITH_WARNINGS"
    assert output["summary"]["warnings"] == 1


def test_strict_mode_accepts_a_clean_report(monkeypatch, capsys) -> None:
    report = _report("PASS")
    _stub_report(monkeypatch, report)

    exit_code = runtime_role_preflight.main(["--format", "json", "--strict"])
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert output["status"] == "PASS"
    assert output["summary"]["warnings"] == 0
    assert output["summary"]["critical"] == 0


def test_critical_findings_block_even_without_strict_mode(monkeypatch, capsys) -> None:
    report = _report("FAIL", critical=1)
    _stub_report(monkeypatch, report)

    exit_code = runtime_role_preflight.main(["--format", "json"])
    output = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert output["status"] == "FAIL"
    assert output["summary"]["critical"] == 1
