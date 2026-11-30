from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.services.accounting.organization_settings_service import OrganizationSettingsService


class FakeSession:
    def __init__(self, scalar_values):
        self.scalar = AsyncMock(side_effect=scalar_values)
        self.flush = AsyncMock()
        self.commit = AsyncMock()
        self.rollback = AsyncMock()
        self.refresh = AsyncMock()


@pytest.mark.asyncio
async def test_configures_currency_once_and_audits_the_change() -> None:
    organization = SimpleNamespace(id="org-1", functional_currency_code=None)
    session = FakeSession([organization, None])
    service = OrganizationSettingsService(session)
    service.audit_repository.append = AsyncMock()

    result = await service.configure_functional_currency("org-1", "owner-1", "XAF")

    assert organization.functional_currency_code == "XAF"
    assert result.configured is True
    assert result.functional_currency_code == "XAF"
    session.commit.assert_awaited_once()
    service.audit_repository.append.assert_awaited_once()
    audit_context = service.audit_repository.append.await_args.args[0]
    assert audit_context.action == "ORGANIZATION_FUNCTIONAL_CURRENCY_CONFIGURED"


@pytest.mark.asyncio
async def test_same_currency_retry_is_idempotent_without_duplicate_audit() -> None:
    organization = SimpleNamespace(id="org-1", functional_currency_code="XAF")
    session = FakeSession([organization])
    service = OrganizationSettingsService(session)
    service.audit_repository.append = AsyncMock()

    result = await service.configure_functional_currency("org-1", "owner-1", "XAF")

    assert result.functional_currency_code == "XAF"
    session.commit.assert_not_awaited()
    service.audit_repository.append.assert_not_awaited()


@pytest.mark.asyncio
async def test_different_currency_cannot_replace_configured_value() -> None:
    organization = SimpleNamespace(id="org-1", functional_currency_code="XAF")
    session = FakeSession([organization])
    service = OrganizationSettingsService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.configure_functional_currency("org-1", "owner-1", "EUR")

    assert exc_info.value.status_code == 409
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_journal_history_blocks_first_currency_configuration() -> None:
    organization = SimpleNamespace(id="org-1", functional_currency_code=None)
    session = FakeSession([organization, "journal-1"])
    service = OrganizationSettingsService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.configure_functional_currency("org-1", "owner-1", "XAF")

    assert exc_info.value.status_code == 409
    assert "historical journal currency cannot be inferred" in exc_info.value.detail
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_organization_is_not_configurable() -> None:
    session = FakeSession([None])
    service = OrganizationSettingsService(session)

    with pytest.raises(HTTPException) as exc_info:
        await service.configure_functional_currency("missing", "owner-1", "XAF")

    assert exc_info.value.status_code == 404
    session.commit.assert_not_awaited()
