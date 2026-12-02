from datetime import date
from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.models.customer_receipt import CustomerReceipt
from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_statement_import import (
    BankStatementImport,
    BankStatementImportLine,
)
from app.models.treasury.bank_transaction import BankTransaction


class CustomerReceiptBankMatchingRepository:
    """Read-only queries joining the current statement-import and receipt models."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_bank_account(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
    ) -> TreasuryBankAccount | None:
        return await self.session.scalar(
            select(TreasuryBankAccount).where(
                TreasuryBankAccount.organization_id == organization_id,
                TreasuryBankAccount.id == treasury_bank_account_id,
            )
        )

    async def get_bank_transaction(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
    ) -> BankTransaction | None:
        return await self.session.scalar(
            select(BankTransaction).where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.treasury_bank_account_id == treasury_bank_account_id,
                BankTransaction.id == transaction_id,
            )
        )

    async def get_source_import(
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

    async def get_source_line(
        self,
        organization_id: str,
        import_id: str,
        transaction_id: str,
        external_id: str,
    ) -> BankStatementImportLine | None:
        return await self.session.scalar(
            select(BankStatementImportLine).where(
                BankStatementImportLine.organization_id == organization_id,
                BankStatementImportLine.statement_import_id == import_id,
                BankStatementImportLine.bank_transaction_id == transaction_id,
                BankStatementImportLine.external_id == external_id,
            )
        )

    async def list_candidate_receipts(
        self,
        organization_id: str,
        *,
        currency_code: str,
        transaction_date: date,
        amount: Decimal,
        reference_values: set[str],
        limit: int,
    ) -> list[CustomerReceipt]:
        predicates = [
            and_(
                CustomerReceipt.currency_code == currency_code,
                CustomerReceipt.receipt_date == transaction_date,
                CustomerReceipt.amount == amount,
            )
        ]
        if reference_values:
            predicates.append(CustomerReceipt.receipt_number.in_(sorted(reference_values)))

        result = await self.session.scalars(
            select(CustomerReceipt)
            .where(
                CustomerReceipt.organization_id == organization_id,
                or_(*predicates),
            )
            .order_by(
                CustomerReceipt.receipt_date.desc(),
                CustomerReceipt.receipt_number,
                CustomerReceipt.id,
            )
            .limit(limit + 1)
        )
        return list(result.all())

    async def count_competing_bank_transactions(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        *,
        transaction_id: str,
        transaction_date: date,
        amount: Decimal,
    ) -> int:
        value = await self.session.scalar(
            select(func.count(BankTransaction.id)).where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.treasury_bank_account_id == treasury_bank_account_id,
                BankTransaction.id != transaction_id,
                BankTransaction.transaction_date == transaction_date,
                BankTransaction.amount == amount,
                BankTransaction.amount > 0,
            )
        )
        return int(value or 0)
