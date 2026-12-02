from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.treasury.statement_balance_position_repository import (
    StatementBalancePositionRepository,
)
from app.schemas.treasury.statement_balance_position import (
    StatementBalanceStatus,
    TreasuryStatementBalanceAccount,
    TreasuryStatementBalanceCurrencyTotal,
    TreasuryStatementBalancePositionResponse,
)


class TreasuryStatementBalancePositionService:
    """Read-only, statement-evidence-based balance position; never a live bank balance."""

    def __init__(self, session: AsyncSession) -> None:
        self.repository = StatementBalancePositionRepository(session)

    async def get_position(
        self,
        organization_id: str,
    ) -> TreasuryStatementBalancePositionResponse:
        rows = await self.repository.list_latest_candidates(organization_id)
        accounts: list[TreasuryStatementBalanceAccount] = []
        totals: dict[str, dict[str, Decimal | int]] = {}

        accounts_with_balance = 0
        for row in rows:
            currency_code = row["currency_code"]
            currency_total = totals.setdefault(
                currency_code,
                {
                    "active_bank_accounts": 0,
                    "accounts_with_balance": 0,
                    "known_total": Decimal("0.00"),
                },
            )
            currency_total["active_bank_accounts"] += 1

            candidate_import_id = row["candidate_import_id"]
            candidate_content_count = (
                int(row["distinct_content_count"])
                if row["distinct_content_count"] is not None
                else None
            )
            candidate_source_available = row["candidate_source_size_bytes"] is not None

            if candidate_import_id is None:
                balance_status = StatementBalanceStatus.NO_IMPORTED_STATEMENT
            elif candidate_content_count is not None and candidate_content_count > 1:
                balance_status = StatementBalanceStatus.AMBIGUOUS_LATEST_STATEMENT
            elif (
                row["candidate_format_version"] != "CSV_V2"
                or row["candidate_closing_balance"] is None
            ):
                balance_status = StatementBalanceStatus.BALANCE_NOT_PROVIDED
            elif not candidate_source_available:
                balance_status = StatementBalanceStatus.SOURCE_EVIDENCE_UNAVAILABLE
            else:
                balance_status = StatementBalanceStatus.BALANCE_AVAILABLE

            reported_balance = (
                Decimal(row["candidate_closing_balance"])
                if balance_status is StatementBalanceStatus.BALANCE_AVAILABLE
                else None
            )
            if reported_balance is not None:
                accounts_with_balance += 1
                currency_total["accounts_with_balance"] += 1
                currency_total["known_total"] += reported_balance

            accounts.append(
                TreasuryStatementBalanceAccount(
                    bank_account_id=row["bank_account_id"],
                    ledger_account_id=row["ledger_account_id"],
                    bank_name=row["bank_name"],
                    account_name=row["account_name"],
                    currency_code=currency_code,
                    candidate_import_id=candidate_import_id,
                    candidate_imported_at=row["candidate_imported_at"],
                    last_transaction_date=row["last_transaction_date"],
                    candidate_format_version=row["candidate_format_version"],
                    candidate_content_count=candidate_content_count,
                    candidate_source_available=candidate_source_available,
                    source_content_hash=row["source_content_hash"],
                    reported_closing_balance=reported_balance,
                    status=balance_status,
                )
            )

        currency_totals = [
            TreasuryStatementBalanceCurrencyTotal(
                currency_code=currency_code,
                known_reported_balance_total=(
                    values["known_total"]
                    if values["accounts_with_balance"] > 0
                    else None
                ),
                active_bank_accounts=int(values["active_bank_accounts"]),
                accounts_with_balance=int(values["accounts_with_balance"]),
                coverage_complete=(
                    values["active_bank_accounts"] > 0
                    and values["accounts_with_balance"]
                    == values["active_bank_accounts"]
                ),
            )
            for currency_code, values in sorted(totals.items())
        ]

        active_account_count = len(accounts)
        return TreasuryStatementBalancePositionResponse(
            organization_id=organization_id,
            generated_at=datetime.now(timezone.utc),
            active_bank_accounts=active_account_count,
            accounts_with_balance=accounts_with_balance,
            coverage_complete=(
                active_account_count > 0
                and accounts_with_balance == active_account_count
            ),
            currency_totals=currency_totals,
            accounts=accounts,
        )
