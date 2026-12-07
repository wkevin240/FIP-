from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.treasury.bank_reconciliation_ledger_link import (
    BankReconciliationLedgerLink,
)


class BankReconciliationLedgerLinkRepository:
    """Tenant-scoped queries for immutable reconciliation-to-ledger links."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_by_idempotency_key(
        self,
        organization_id: str,
        reconciliation_event_id: str,
        actor_id: str,
        idempotency_key: str,
    ) -> BankReconciliationLedgerLink | None:
        return await self.session.scalar(
            select(BankReconciliationLedgerLink).where(
                BankReconciliationLedgerLink.organization_id == organization_id,
                BankReconciliationLedgerLink.reconciliation_event_id == reconciliation_event_id,
                BankReconciliationLedgerLink.actor_id == actor_id,
                BankReconciliationLedgerLink.idempotency_key == idempotency_key,
            )
        )

    async def get_latest_for_update(
        self,
        organization_id: str,
        reconciliation_event_id: str,
    ) -> BankReconciliationLedgerLink | None:
        return await self.session.scalar(
            select(BankReconciliationLedgerLink)
            .where(
                BankReconciliationLedgerLink.organization_id == organization_id,
                BankReconciliationLedgerLink.reconciliation_event_id == reconciliation_event_id,
            )
            .order_by(desc(BankReconciliationLedgerLink.link_sequence))
            .limit(1)
            .with_for_update()
        )

    async def list_for_event(
        self,
        organization_id: str,
        reconciliation_event_id: str,
    ) -> list[BankReconciliationLedgerLink]:
        rows = await self.session.scalars(
            select(BankReconciliationLedgerLink)
            .where(
                BankReconciliationLedgerLink.organization_id == organization_id,
                BankReconciliationLedgerLink.reconciliation_event_id == reconciliation_event_id,
            )
            .order_by(BankReconciliationLedgerLink.link_sequence)
        )
        return list(rows.all())
