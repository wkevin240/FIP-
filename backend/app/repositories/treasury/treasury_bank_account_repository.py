from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.accounting.account import Account
from app.models.treasury.bank_account import TreasuryBankAccount


class TreasuryBankAccountRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_ledger_account(
        self,
        organization_id: str,
        ledger_account_id: str,
        *,
        for_update: bool = False,
    ) -> Account | None:
        statement = select(Account).where(
            Account.organization_id == organization_id,
            Account.id == ledger_account_id,
        )
        if for_update:
            statement = statement.with_for_update()
        return await self.session.scalar(statement)

    async def get_by_ledger_account(
        self,
        organization_id: str,
        ledger_account_id: str,
    ) -> TreasuryBankAccount | None:
        return await self.session.scalar(
            select(TreasuryBankAccount).where(
                TreasuryBankAccount.organization_id == organization_id,
                TreasuryBankAccount.ledger_account_id == ledger_account_id,
            )
        )

    async def get(
        self,
        organization_id: str,
        bank_account_id: str,
    ) -> TreasuryBankAccount | None:
        return await self.session.scalar(
            select(TreasuryBankAccount).where(
                TreasuryBankAccount.organization_id == organization_id,
                TreasuryBankAccount.id == bank_account_id,
            )
        )

    async def list(self, organization_id: str) -> list[TreasuryBankAccount]:
        result = await self.session.scalars(
            select(TreasuryBankAccount)
            .where(TreasuryBankAccount.organization_id == organization_id)
            .order_by(TreasuryBankAccount.account_name, TreasuryBankAccount.id)
        )
        return list(result.all())

    def add(self, bank_account: TreasuryBankAccount) -> None:
        self.session.add(bank_account)
