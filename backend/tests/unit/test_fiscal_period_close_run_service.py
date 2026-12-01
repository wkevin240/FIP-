from app.services.accounting.fiscal_period_close_run_service import (
    FiscalPeriodCloseRunService,
)


def test_close_run_snapshot_hash_is_canonical_and_content_sensitive() -> None:
    first = {"ledger_gate_passed": True, "checks": [{"code": "GL", "count": 0}]}
    reordered = {"checks": [{"count": 0, "code": "GL"}], "ledger_gate_passed": True}
    changed = {"ledger_gate_passed": True, "checks": [{"code": "GL", "count": 1}]}

    first_json, first_hash = FiscalPeriodCloseRunService._canonical_snapshot(first)
    reordered_json, reordered_hash = FiscalPeriodCloseRunService._canonical_snapshot(reordered)
    changed_json, changed_hash = FiscalPeriodCloseRunService._canonical_snapshot(changed)

    assert first_json == reordered_json
    assert first_hash == reordered_hash
    assert first_hash != changed_hash
    assert len(first_hash) == 64
    assert changed_json != first_json
