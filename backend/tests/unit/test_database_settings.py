import pytest
from pydantic import ValidationError

from app.core.config import Settings


def settings(**overrides) -> Settings:
    values = {
        "POSTGRES_PASSWORD": "runtime-password",
        "ACCESS_TOKEN_EXPIRE_MINUTES": 60 * 24,
        "POSTGRES_MIGRATION_USER": "",
        "POSTGRES_MIGRATION_PASSWORD": "",
        "SECRET_KEY": "unit-test-signing-key-with-at-least-32-characters",
    }
    values.update(overrides)
    return Settings(**values)


def test_non_production_migrations_fall_back_to_runtime_database_uri() -> None:
    config = settings(ENVIRONMENT="test")
    assert config.migration_async_database_uri == config.async_database_uri


def test_production_api_does_not_require_migration_credentials() -> None:
    config = settings(ENVIRONMENT="production")
    assert config.async_database_uri.startswith("postgresql+asyncpg://fip_user:")
    with pytest.raises(RuntimeError, match="Production migration database credentials are required"):
        _ = config.migration_async_database_uri


def test_production_migration_credentials_must_be_complete_and_distinct() -> None:
    with pytest.raises(ValidationError, match="must be configured together"):
        settings(
            ENVIRONMENT="production",
            POSTGRES_MIGRATION_USER="fip_migrator",
            POSTGRES_MIGRATION_PASSWORD="",
        )

    with pytest.raises(ValidationError, match="must differ from the runtime"):
        settings(
            ENVIRONMENT="production",
            POSTGRES_MIGRATION_USER="fip_user",
            POSTGRES_MIGRATION_PASSWORD="migration-password",
        )


def test_runtime_and_migration_uris_use_their_own_credentials_and_escape_passwords() -> None:
    config = settings(
        ENVIRONMENT="production",
        POSTGRES_USER="fip_user",
        POSTGRES_PASSWORD="runtime@password",
        POSTGRES_MIGRATION_USER="fip_migrator",
        POSTGRES_MIGRATION_PASSWORD="migration@password:with/slash",
        POSTGRES_SERVER="db.internal",
        POSTGRES_PORT="5432",
        POSTGRES_DB="fip_db",
    )

    assert "fip_user:runtime%40password@" in config.async_database_uri
    assert "fip_migrator:migration%40password%3Awith%2Fslash@" in (
        config.migration_async_database_uri
    )
    assert config.async_database_uri != config.migration_async_database_uri
