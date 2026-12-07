from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.audit_context import AuditContext
from app.models.treasury.bank_account import TreasuryBankAccount
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.repositories.treasury.treasury_bank_account_repository import TreasuryBankAccountRepository
from app.schemas.treasury.bank_account import TreasuryBankAccountCreate


class TreasuryBankAccountService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repository = TreasuryBankAccountRepository(session)
        self.audit_repository = AuditLogRepository(session)

    async def create(
        self,
        organization_id: str,
        actor_id: str,
        data: TreasuryBankAccountCreate,
    ) -> TreasuryBankAccount:
        ledger_account = await self.repository.get_ledger_account(
            organization_id,
            data.ledger_account_id,
            for_update=True,
        )
        if ledger_account is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Ledger account not found",
            )
        if not ledger_account.is_active:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An inactive ledger account cannot be registered as a bank account",
            )
        existing = await self.repository.get_by_ledger_account(
            organization_id,
            data.ledger_account_id,
        )
        if existing is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Ledger account is already registered as a treasury bank account",
            )

        bank_account = TreasuryBankAccount(
            organization_id=organization_id,
            ledger_account_id=data.ledger_account_id,
            bank_name=data.bank_name,
            account_name=data.account_name,
            currency_code=data.currency_code,
            is_active=True,
            created_by=actor_id,
        )
        self.repository.add(bank_account)
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="TREASURY_BANK_ACCOUNT_REGISTERED",
                ),
                entity_type="treasury_bank_account",
                entity_id=bank_account.id,
                payload={
                    "ledger_account_id": bank_account.ledger_account_id,
                    "bank_name": bank_account.bank_name,
                    "account_name": bank_account.account_name,
                    "currency_code": bank_account.currency_code,
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Treasury bank account conflicts with existing data",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise
        await self.session.refresh(bank_account)
        return bank_account

    async def list(self, organization_id: str) -> list[TreasuryBankAccount]:
        return await self.repository.list(organization_id)
