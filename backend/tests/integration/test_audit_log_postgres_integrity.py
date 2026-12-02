import os

import asyncpg
import pytest


@pytest.mark.asyncio
async def test_audit_log_schema_is_tenant_scoped_and_append_ordered() -> None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        pytest.skip("PostgreSQL integration environment is not configured")

    connection = await asyncpg.connect(
        host=server,
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "fip_user"),
        password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )
    try:
        runtime_can_truncate = await connection.fetchval(
            "SELECT has_table_privilege(current_user, 'public.audit_logs', 'TRUNCATE')"
        )
        assert runtime_can_truncate is False

        columns = await connection.fetch(
            """
            SELECT column_name, is_nullable
            FROM information_schema.columns
            WHERE table_name = 'audit_logs'
            ORDER BY ordinal_position
            """
        )
        column_names = [row["column_name"] for row in columns]
        assert "organization_id" in column_names
        assert "sequence_no" in column_names
        assert "previous_hash" in column_names
        assert "record_hash" in column_names
        assert "payload_json" in column_names

        constraints = await connection.fetch(
            """
            SELECT conname
            FROM pg_constraint
            WHERE conrelid = 'audit_logs'::regclass
            """
        )
        names = {row["conname"] for row in constraints}
        assert "uq_audit_log_organization_sequence" in names
        assert "uq_audit_log_organization_hash" in names
        assert "ck_audit_log_sequence_positive" in names

        triggers = await connection.fetch(
            """
            SELECT tgname, tgenabled::text AS enabled_mode, pg_get_triggerdef(oid) AS definition
            FROM pg_trigger
            WHERE tgrelid = 'audit_logs'::regclass
              AND NOT tgisinternal
            ORDER BY tgname
            """
        )
        trigger_definitions = {row["tgname"]: row["definition"] for row in triggers}
        trigger_enabled_modes = {row["tgname"]: row["enabled_mode"] for row in triggers}
        assert "trg_audit_logs_no_update" in trigger_definitions
        assert "trg_audit_logs_no_delete" in trigger_definitions
        assert "BEFORE UPDATE" in trigger_definitions["trg_audit_logs_no_update"]
        assert "BEFORE DELETE" in trigger_definitions["trg_audit_logs_no_delete"]
        assert "fip_audit_logs_append_only" in trigger_definitions["trg_audit_logs_no_update"]
        assert "fip_audit_logs_append_only" in trigger_definitions["trg_audit_logs_no_delete"]
        assert "trg_audit_logs_no_truncate" in trigger_definitions
        assert "BEFORE TRUNCATE" in trigger_definitions["trg_audit_logs_no_truncate"]
        assert "fip_audit_logs_append_only" in trigger_definitions["trg_audit_logs_no_truncate"]
        assert all(
            trigger_enabled_modes.get(name) in {"O", "A"}
            for name in (
                "trg_audit_logs_no_update",
                "trg_audit_logs_no_delete",
                "trg_audit_logs_no_truncate",
            )
        ), trigger_enabled_modes
    finally:
        await connection.close()

@pytest.mark.asyncio
async def test_audit_logs_reject_truncate_even_for_privileged_operator() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required to exercise the audit-log TRUNCATE trigger"
        )

    connection = await asyncpg.connect(
        host=server,
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=cleanup_user,
        password=cleanup_password,
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )
    try:
        definition = await connection.fetchval(
            """
            SELECT pg_get_triggerdef(oid)
              FROM pg_trigger
             WHERE tgrelid = 'public.audit_logs'::regclass
               AND tgname = 'trg_audit_logs_no_truncate'
               AND NOT tgisinternal
            """
        )
        assert definition is not None
        assert "BEFORE TRUNCATE" in definition
        assert "fip_audit_logs_append_only" in definition

        before_count = await connection.fetchval(
            "SELECT count(*) FROM public.audit_logs"
        )
        async with connection.transaction():
            with pytest.raises(asyncpg.PostgresError) as truncate_error:
                async with connection.transaction():
                    await connection.execute(
                        "TRUNCATE TABLE public.audit_logs"
                    )
            assert truncate_error.value.sqlstate == "55000"

        after_count = await connection.fetchval(
            "SELECT count(*) FROM public.audit_logs"
        )
        assert after_count == before_count
    finally:
        await connection.close()

