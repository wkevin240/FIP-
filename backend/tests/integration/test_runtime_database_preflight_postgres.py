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

                assert report["status"] in {"PASS", "PASS_WITH_WARNINGS"}, report["findings"]
                assert report["summary"]["critical"] == 0
                assert report["database"]["current_role"] == username
                assert report["summary"]["schemas"] >= 1
                assert report["summary"]["relations"] >= 2
                assert "trigger_routines" in inventory
                assert "event_trigger_routines" in inventory
                assert all(
                    trigger["can_insert"] or trigger["can_update"] or trigger["can_delete"] or trigger["can_truncate"]
                    for trigger in inventory["trigger_routines"]
                )
                assert any(
                    grant["owner_role"] == "fip_migrator"
                    and grant["schema_name"] == "public"
                    and grant["grantee"] == "PUBLIC"
                    for grant in inventory["default_function_privileges"]
                ), "implicit PostgreSQL PUBLIC EXECUTE defaults must be inventoried"
                assert any(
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
