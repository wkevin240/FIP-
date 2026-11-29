from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.customer_receipt import CustomerReceipt
from app.models.treasury.bank_reconciliation_event import BankReconciliationEvent
from app.models.treasury.bank_transaction import BankTransaction


class BankReconciliationEventRepository:
    """Tenant-scoped persistence queries for append-only reconciliation events."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_transaction(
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

    async def get_transaction_for_update(
        self,
        organization_id: str,
        treasury_bank_account_id: str,
        transaction_id: str,
    ) -> BankTransaction | None:
        return await self.session.scalar(
            select(BankTransaction)
            .where(
                BankTransaction.organization_id == organization_id,
                BankTransaction.treasury_bank_account_id == treasury_bank_account_id,
                BankTransaction.id == transaction_id,
            )
            .with_for_update()
        )

    async def get_receipt(
        self,
        organization_id: str,
        receipt_id: str,
    ) -> CustomerReceipt | None:
        return await self.session.scalar(
            select(CustomerReceipt).where(
                CustomerReceipt.organization_id == organization_id,
                CustomerReceipt.id == receipt_id,
            )
        )

    async def get_latest_for_update(
        self,
        organization_id: str,
        transaction_id: str,
    ) -> BankReconciliationEvent | None:
        return await self.session.scalar(
            select(BankReconciliationEvent)
            .where(
                BankReconciliationEvent.organization_id == organization_id,
                BankReconciliationEvent.bank_transaction_id == transaction_id,
            )
            .order_by(desc(BankReconciliationEvent.event_sequence))
            .limit(1)
            .with_for_update()
        )

    async def get_by_idempotency_key(
        self,
        organization_id: str,
        transaction_id: str,
        actor_id: str,
        idempotency_key: str,
    ) -> BankReconciliationEvent | None:
        return await self.session.scalar(
            select(BankReconciliationEvent).where(
                BankReconciliationEvent.organization_id == organization_id,
                BankReconciliationEvent.bank_transaction_id == transaction_id,
                BankReconciliationEvent.actor_id == actor_id,
                BankReconciliationEvent.idempotency_key == idempotency_key,
            )
        )

    async def list_for_transaction(
        self,
        organization_id: str,
        transaction_id: str,
    ) -> list[BankReconciliationEvent]:
        result = await self.session.scalars(
            select(BankReconciliationEvent)
            .where(
                BankReconciliationEvent.organization_id == organization_id,
                BankReconciliationEvent.bank_transaction_id == transaction_id,
            )
            .order_by(BankReconciliationEvent.event_sequence)
        )
        return list(result.all())
