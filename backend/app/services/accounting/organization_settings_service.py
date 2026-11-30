from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.audit_context import AuditContext
from app.models.accounting.journal_entry import JournalEntry
from app.models.organization import Organization
from app.repositories.audit.audit_log_repository import AuditLogRepository
from app.schemas.accounting.organization_settings import FunctionalCurrencyResponse


class OrganizationSettingsService:
    """Manage organization-wide accounting settings with explicit history boundaries."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.audit_repository = AuditLogRepository(session)

    @staticmethod
    def _response(organization: Organization) -> FunctionalCurrencyResponse:
        return FunctionalCurrencyResponse(
            organization_id=organization.id,
            functional_currency_code=organization.functional_currency_code,
            configured=organization.functional_currency_code is not None,
        )

    async def get_functional_currency(
        self,
        organization_id: str,
    ) -> FunctionalCurrencyResponse:
        organization = await self.session.scalar(
            select(Organization).where(Organization.id == organization_id)
        )
        if organization is None:
            raise HTTPException(status_code=404, detail="Organization not found")
        return self._response(organization)

    async def configure_functional_currency(
        self,
        organization_id: str,
        actor_id: str,
        currency_code: str,
    ) -> FunctionalCurrencyResponse:
        organization = await self.session.scalar(
            select(Organization)
            .where(Organization.id == organization_id)
            .with_for_update()
        )
        if organization is None:
            raise HTTPException(status_code=404, detail="Organization not found")

        current_code = organization.functional_currency_code
        if current_code == currency_code:
            return self._response(organization)
        if current_code is not None:
            raise HTTPException(
                status_code=409,
                detail="Functional currency is immutable once configured",
            )

        existing_journal_id = await self.session.scalar(
            select(JournalEntry.id)
            .where(JournalEntry.organization_id == organization_id)
            .limit(1)
        )
        if existing_journal_id is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Functional currency must be configured before the first journal entry; "
                    "historical journal currency cannot be inferred"
                ),
            )

        organization.functional_currency_code = currency_code
        try:
            await self.session.flush()
            await self.audit_repository.append(
                AuditContext(
                    organization_id=organization_id,
                    actor_id=actor_id,
                    action="ORGANIZATION_FUNCTIONAL_CURRENCY_CONFIGURED",
                ),
                entity_type="organization",
                entity_id=organization_id,
                payload={
                    "previous_functional_currency_code": None,
                    "functional_currency_code": currency_code,
                    "configuration_policy": "ONE_TIME_BEFORE_FIRST_JOURNAL",
                },
            )
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            raise HTTPException(
                status_code=409,
                detail="Functional currency configuration conflicts with existing financial history",
            ) from exc
        except Exception:
            await self.session.rollback()
            raise

        await self.session.refresh(organization)
        return self._response(organization)
