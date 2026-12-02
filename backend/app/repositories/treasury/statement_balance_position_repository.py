from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_statement_import import BankStatementImport, BankStatementImportLine
from app.models.treasury.bank_transaction import BankTransaction


class StatementBalancePositionRepository:
    """Read-only projection of the latest imported statement per active bank account."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_latest_candidates(self, organization_id: str) -> list[dict]:
        last_line_per_import = (
            select(
                BankStatementImportLine.organization_id.label("organization_id"),
                BankStatementImportLine.statement_import_id.label("import_id"),
                BankTransaction.transaction_date.label("last_transaction_date"),
                func.row_number()
                .over(
                    partition_by=(
                        BankStatementImportLine.organization_id,
                        BankStatementImportLine.statement_import_id,
                    ),
                    order_by=(
                        BankStatementImportLine.line_number.desc(),
                        BankStatementImportLine.id.desc(),
                    ),
                )
                .label("line_rank"),
            )
            .join(
                BankTransaction,
                and_(
                    BankTransaction.organization_id == BankStatementImportLine.organization_id,
                    BankTransaction.id == BankStatementImportLine.bank_transaction_id,
                ),
            )
            .where(BankStatementImportLine.organization_id == organization_id)
            .subquery()
        )

        import_dates = (
            select(
                last_line_per_import.c.organization_id,
                last_line_per_import.c.import_id,
                last_line_per_import.c.last_transaction_date,
            )
            .where(last_line_per_import.c.line_rank == 1)
            .subquery()
        )

        same_date_content = (
            select(
                BankStatementImport.organization_id.label("organization_id"),
                BankStatementImport.treasury_bank_account_id.label("bank_account_id"),
                import_dates.c.last_transaction_date,
                func.count(func.distinct(BankStatementImport.content_hash)).label(
                    "distinct_content_count"
                ),
            )
            .join(
                import_dates,
                and_(
                    import_dates.c.organization_id == BankStatementImport.organization_id,
                    import_dates.c.import_id == BankStatementImport.id,
                ),
            )
            .where(BankStatementImport.organization_id == organization_id)
            .group_by(
                BankStatementImport.organization_id,
                BankStatementImport.treasury_bank_account_id,
                import_dates.c.last_transaction_date,
            )
            .subquery()
        )

        ranked_imports = (
            select(
                BankStatementImport.id.label("candidate_import_id"),
                BankStatementImport.organization_id.label("organization_id"),
                BankStatementImport.treasury_bank_account_id.label("bank_account_id"),
                BankStatementImport.created_at.label("candidate_imported_at"),
                BankStatementImport.format_version.label("candidate_format_version"),
                BankStatementImport.closing_balance.label("candidate_closing_balance"),
                BankStatementImport.content_hash.label("source_content_hash"),
                BankStatementImport.source_size_bytes.label("candidate_source_size_bytes"),
                import_dates.c.last_transaction_date,
                same_date_content.c.distinct_content_count,
                func.row_number()
                .over(
                    partition_by=BankStatementImport.treasury_bank_account_id,
                    order_by=(
                        import_dates.c.last_transaction_date.desc(),
                        BankStatementImport.created_at.desc(),
                        BankStatementImport.id.desc(),
                    ),
                )
                .label("import_rank"),
            )
            .join(
                import_dates,
                and_(
                    import_dates.c.organization_id == BankStatementImport.organization_id,
                    import_dates.c.import_id == BankStatementImport.id,
                ),
            )
            .join(
                same_date_content,
                and_(
                    same_date_content.c.organization_id == BankStatementImport.organization_id,
                    same_date_content.c.bank_account_id
                    == BankStatementImport.treasury_bank_account_id,
                    same_date_content.c.last_transaction_date
                    == import_dates.c.last_transaction_date,
                ),
            )
            .where(BankStatementImport.organization_id == organization_id)
            .subquery()
        )

        latest_imports = (
            select(ranked_imports)
            .where(ranked_imports.c.import_rank == 1)
            .subquery()
        )

        statement = (
            select(
                TreasuryBankAccount.id.label("bank_account_id"),
                TreasuryBankAccount.ledger_account_id,
                TreasuryBankAccount.bank_name,
                TreasuryBankAccount.account_name,
                TreasuryBankAccount.currency_code,
                latest_imports.c.candidate_import_id,
                latest_imports.c.candidate_imported_at,
                latest_imports.c.last_transaction_date,
                latest_imports.c.candidate_format_version,
                latest_imports.c.candidate_closing_balance,
                latest_imports.c.source_content_hash,
                latest_imports.c.candidate_source_size_bytes,
                latest_imports.c.distinct_content_count,
            )
            .outerjoin(
                latest_imports,
                and_(
                    latest_imports.c.organization_id
                    == TreasuryBankAccount.organization_id,
                    latest_imports.c.bank_account_id == TreasuryBankAccount.id,
                ),
            )
            .where(
                TreasuryBankAccount.organization_id == organization_id,
                TreasuryBankAccount.is_active.is_(True),
            )
            .order_by(
                TreasuryBankAccount.currency_code,
                TreasuryBankAccount.account_name,
                TreasuryBankAccount.id,
            )
        )
        result = await self.session.execute(statement)
        return [dict(row) for row in result.mappings().all()]
