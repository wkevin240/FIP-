from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_statement_import import BankStatementImport, BankStatementImportLine
from app.models.treasury.bank_transaction import BankTransaction


class BankStatementImportRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_bank_account(
        self,
        organization_id: str,
        bank_account_id: str,
        *,
        for_update: bool = False,
    ) -> TreasuryBankAccount | None:
        statement = select(TreasuryBankAccount).where(
            TreasuryBankAccount.organization_id == organization_id,
            TreasuryBankAccount.id == bank_account_id,
        )
        if for_update:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def get_import_by_key(
        self,
        organization_id: str,
        idempotency_key: str,
    ) -> BankStatementImport | None:
        return await self.session.scalar(
            select(BankStatementImport).where(
                BankStatementImport.organization_id == organization_id,
                BankStatementImport.idempotency_key == idempotency_key,
            )
        )

    async def get_import(
        self,
        organization_id: str,
        import_id: str,
    ) -> BankStatementImport | None:
        return await self.session.scalar(
            select(BankStatementImport).where(
                BankStatementImport.organization_id == organization_id,
                BankStatementImport.id == import_id,
            )
        )

    async def get_import_with_source(
        self,
        organization_id: str,
        import_id: str,
    ) -> BankStatementImport | None:
        return await self.session.scalar(
            select(BankStatementImport)
            .options(undefer(BankStatementImport.source_content))
            .where(
                BankStatementImport.organization_id == organization_id,
                BankStatementImport.id == import_id,
            )
        )

    async def list_lines(
        self,
        organization_id: str,
        import_id: str,
    ) -> list[BankStatementImportLine]:
        result = await self.session.scalars(
            select(BankStatementImportLine)
            .where(
                BankStatementImportLine.organization_id == organization_id,
                BankStatementImportLine.statement_import_id == import_id,
            )
            .order_by(BankStatementImportLine.line_number, BankStatementImportLine.id)
        )
        return list(result.all())

    async def get_transactions_by_external_ids(
        self,
        organization_id: str,
        bank_account_id: str,
        external_ids: set[str],
    ) -> dict[str, BankTransaction]:
        if not external_ids:
            return {}
        result = await self.session.scalars(
            select(BankTransaction).where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.treasury_bank_account_id == bank_account_id,
                BankTransaction.external_id.in_(sorted(external_ids)),
            )
        )
        return {transaction.external_id: transaction for transaction in result.all()}

    async def list_transactions(
        self,
        organization_id: str,
        bank_account_id: str,
        *,
        skip: int,
        limit: int,
    ) -> list[BankTransaction]:
        result = await self.session.scalars(
            select(BankTransaction)
            .where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.treasury_bank_account_id == bank_account_id,
            )
            .order_by(
                BankTransaction.transaction_date.desc(),
                BankTransaction.external_id,
                BankTransaction.id,
            )
            .offset(skip)
            .limit(limit)
        )
        return list(result.all())

    async def lock_resources(self, resources: set[str]) -> None:
        bind = self.session.bind
        if bind is None or bind.dialect.name != "postgresql":
            return
        for resource in sorted(resources):
            await self.session.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:resource, 0))"),
                {"resource": resource},
            )

    def add_import(self, statement_import: BankStatementImport) -> None:
        self.session.add(statement_import)

    def add_transaction(self, transaction: BankTransaction) -> None:
        self.session.add(transaction)

    def add_lines(self, lines: list[BankStatementImportLine]) -> None:
        self.session.add_all(lines)
