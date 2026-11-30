from datetime import date

from app.core.enums.accounting import FiscalPeriodStatus
from app.schemas.accounting.fiscal_period import FiscalPeriodCloseChecklistResponse


def test_close_checklist_schema_accepts_treasury_review_checks():
    response = FiscalPeriodCloseChecklistResponse.model_validate(
        {
            "period_id": "period-unit",
            "organization_id": "org-unit",
            "status": FiscalPeriodStatus.OPEN,
            "start_date": date(2026, 1, 1),
            "end_date": date(2026, 1, 31),
            "ledger_gate_passed": True,
            "review_required": True,
            "checks": [
                {
                    "code": "BANK_TRANSACTIONS_WITHOUT_ACTIVE_CONFIRMED_MATCH",
                    "scope": "TREASURY",
                    "severity": "REVIEW",
                    "count": 2,
                    "passed": False,
                    "blocks_close": False,
                    "message": "Unmatched imported movements require review.",
                    "details": {},
                }
            ],
        }
    )

    assert response.checks[0].scope == "TREASURY"
    assert response.checks[0].count == 2
    assert response.checks[0].blocks_close is False
    assert response.ledger_gate_passed is True
    assert response.review_required is True
