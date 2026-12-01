"""Read-only PostgreSQL contract for the runtime-role preflight."""

import os

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.runtime_role_preflight import (
    build_runtime_preflight_report,
    collect_runtime_database_inventory,
)


@pytest.mark.asyncio
async def test_runtime_preflight_audits_catalogs_in_a_read_only_transaction() -> None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=int(os.getenv("POSTGRES_PORT", "5432")),
            database=os.getenv("POSTGRES_DB", "fip_db"),
        ),
        pool_pre_ping=True,
    )

    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "PASS", report["findings"]
                assert report["summary"]["critical"] == 0
                assert report["summary"]["warnings"] == 0
                assert report["summary"]["default_function_execute_grants"] == 0
                assert report["database"]["current_role"] == username
                assert report["summary"]["schemas"] >= 1
                assert report["summary"]["relations"] >= 2
                assert "trigger_routines" in inventory
                assert "event_trigger_routines" in inventory
                assert not any(
                    routine["return_type"] in {"trigger", "event_trigger"}
                    and routine["executable_by_runtime"] is True
                    for routine in inventory["routines"]
                ), "runtime must not have EXECUTE on trigger-only entry points"
                assert all(
                    trigger["can_insert"] or trigger["can_update"] or trigger["can_delete"] or trigger["can_truncate"]
                    for trigger in inventory["trigger_routines"]
                )
                migration_role = os.getenv("POSTGRES_MIGRATION_USER", "fip_migrator")
                assert not any(
                    grant["owner_role"] == migration_role
                    and grant["schema_name"] == "public"
                    and grant["grantee"] == "PUBLIC"
                    for grant in inventory["default_function_privileges"]
                ), "the migration role must not grant default EXECUTE to PUBLIC"
                assert not any(
                    finding["code"] == "DEFAULT_FUNCTION_EXECUTE"
                    for finding in report["findings"]
                )

                read_only = await connection.scalar(text("SHOW transaction_read_only"))
                assert read_only == "on"

                with pytest.raises(DBAPIError) as denied_write:
                    await connection.execute(
                        text("UPDATE fiscal_periods SET status = status WHERE FALSE")
                    )
                assert getattr(denied_write.value.orig, "sqlstate", None) == "25006"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        await engine.dispose()
