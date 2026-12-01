import pytest

from app.core.config import Settings


def build_settings(**overrides):
    values = {
        "POSTGRES_SERVER": "db.internal",
        "POSTGRES_PORT": "5432",
        "POSTGRES_USER": "fip_user",
        "POSTGRES_PASSWORD": "runtime-secret",
        "POSTGRES_MIGRATION_USER": "fip_migrator",
        "POSTGRES_MIGRATION_PASSWORD": "migration-secret",
        "POSTGRES_DB": "fip_db",
        "SECRET_KEY": "unit-test-signing-key-that-is-long-enough",
    }
    values.update(overrides)
    return Settings(**values)


def test_runtime_and_migration_database_uris_use_distinct_credentials():
    settings = build_settings()

    assert settings.async_database_uri == (
        "postgresql+asyncpg://fip_user:runtime-secret@db.internal:5432/fip_db"
    )
    assert settings.async_migration_database_uri == (
        "postgresql+asyncpg://fip_migrator:migration-secret@db.internal:5432/fip_db"
    )
    assert settings.async_database_uri != settings.async_migration_database_uri


def test_api_runtime_does_not_need_migration_credentials():
    settings = build_settings(
        ENVIRONMENT="production",
        POSTGRES_MIGRATION_USER=None,
        POSTGRES_MIGRATION_PASSWORD=None,
    )

    assert settings.async_database_uri == (
        "postgresql+asyncpg://fip_user:runtime-secret@db.internal:5432/fip_db"
    )
    with pytest.raises(ValueError, match="POSTGRES_MIGRATION_USER is required"):
        _ = settings.async_migration_database_uri


def test_migration_process_does_not_need_runtime_password():
    settings = build_settings(
        ENVIRONMENT="production",
        POSTGRES_PASSWORD=None,
    )

    assert settings.async_migration_database_uri == (
        "postgresql+asyncpg://fip_migrator:migration-secret@db.internal:5432/fip_db"
    )
    with pytest.raises(ValueError, match="POSTGRES_PASSWORD is required"):
        _ = settings.async_database_uri


def test_production_migration_identity_must_differ_from_runtime_identity():
    settings = build_settings(
        ENVIRONMENT="production",
        POSTGRES_MIGRATION_USER="fip_user",
        POSTGRES_MIGRATION_PASSWORD="runtime-secret",
    )

    with pytest.raises(ValueError, match="must differ"):
        _ = settings.async_migration_database_uri
