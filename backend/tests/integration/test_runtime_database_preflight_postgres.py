"""Read-only PostgreSQL contract for the runtime-role preflight."""

import os

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.db.runtime_role_preflight import (
    CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS,
    JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS,
    RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS,
    RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS,
    _normalize_trigger_when_condition,
    SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_TRIGGERS,
    SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_TRIGGERS,
    AUDIT_LOGS_ROW_GUARD_TRIGGERS,
    AUDIT_LOGS_TRUNCATE_GUARD,
    LEDGER_POSTINGS_ROW_GUARD_TRIGGERS,
    LEDGER_POSTINGS_TRUNCATE_GUARD,
    TREASURY_SOURCE_GUARD_TRIGGERS,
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
                expected_guard_keys = {
                    (table_name, trigger_name)
                    for table_name, trigger_name, _, _ in TREASURY_SOURCE_GUARD_TRIGGERS
                }
                observed_guard_rows = {
                    (row["table_name"], row["trigger_name"]): row
                    for row in inventory["treasury_source_guard_triggers"]
                }
                assert expected_guard_keys.issubset(observed_guard_rows)
                expected_functions = {
                    (table_name, trigger_name): function_name
                    for (
                        table_name,
                        trigger_name,
                        _,
                        function_name,
                    ) in TREASURY_SOURCE_GUARD_TRIGGERS
                }
                assert all(
                    observed_guard_rows[key]["enabled_mode"] in {"O", "A"}
                    and observed_guard_rows[key]["function_schema"] == "public"
                    and observed_guard_rows[key]["function_name"] == expected_functions[key]
                    and observed_guard_rows[key]["return_type"] == "trigger"
                    and observed_guard_rows[key]["security_definer"] is False
                    for key in expected_guard_keys
                )
                assert report["summary"]["treasury_source_guard_triggers"] == len(
                    expected_guard_keys
                )
                audit_row_keys = {
                    (table_name, trigger_name)
                    for table_name, trigger_name, _, _ in AUDIT_LOGS_ROW_GUARD_TRIGGERS
                }
                observed_audit_rows = {
                    (row["table_name"], row["trigger_name"]): row
                    for row in inventory["audit_logs_row_guard_triggers"]
                }
                assert audit_row_keys.issubset(observed_audit_rows)
                assert all(
                    observed_audit_rows[key]["enabled_mode"] in {"O", "A"}
                    and observed_audit_rows[key]["trigger_type"]
                    == next(
                        required_type
                        for table_name, trigger_name, required_type, _
                        in AUDIT_LOGS_ROW_GUARD_TRIGGERS
                        if (table_name, trigger_name) == key
                    )
                    and observed_audit_rows[key]["function_schema"] == "public"
                    and observed_audit_rows[key]["function_name"] == "fip_audit_logs_append_only"
                    and observed_audit_rows[key]["return_type"] == "trigger"
                    and observed_audit_rows[key]["security_definer"] is False
                    for key in audit_row_keys
                )
                assert report["summary"]["audit_logs_row_guard_triggers"] == 2
                ledger_table, ledger_trigger_name, _, _ = LEDGER_POSTINGS_TRUNCATE_GUARD
                ledger_guard_rows = inventory["ledger_postings_truncate_guard"]
                assert len(ledger_guard_rows) == 1
                ledger_guard = ledger_guard_rows[0]
                assert ledger_guard["table_name"] == ledger_table
                assert ledger_guard["trigger_name"] == ledger_trigger_name
                assert ledger_guard["enabled_mode"] in {"O", "A"}
                assert ledger_guard["trigger_type"] == 34
                assert ledger_guard["function_schema"] == "public"
                assert ledger_guard["function_name"] == "fip_reject_ledger_postings_truncate"
                assert ledger_guard["return_type"] == "trigger"
                assert ledger_guard["security_definer"] is False
                assert report["summary"]["ledger_postings_truncate_guard"] == 1
                ledger_row_keys = {
                    (table_name, trigger_name)
                    for table_name, trigger_name, _, _ in LEDGER_POSTINGS_ROW_GUARD_TRIGGERS
                }
                expected_ledger_row_types = {
                    (table_name, trigger_name): required_type
                    for table_name, trigger_name, required_type, _
                    in LEDGER_POSTINGS_ROW_GUARD_TRIGGERS
                }
                observed_ledger_rows = {
                    (row["table_name"], row["trigger_name"]): row
                    for row in inventory["ledger_postings_row_guard_triggers"]
                }
                assert ledger_row_keys.issubset(observed_ledger_rows)
                assert all(
                    observed_ledger_rows[key]["enabled_mode"] in {"O", "A"}
                    and observed_ledger_rows[key]["trigger_type"] == expected_ledger_row_types[key]
                    and observed_ledger_rows[key]["function_schema"] == "public"
                    and observed_ledger_rows[key]["function_name"] == "fip_ledger_postings_append_only"
                    and observed_ledger_rows[key]["return_type"] == "trigger"
                    and observed_ledger_rows[key]["security_definer"] is False
                    for key in ledger_row_keys
                )
                assert report["summary"]["ledger_postings_row_guard_triggers"] == 2
                audit_table, audit_trigger_name, _, _ = AUDIT_LOGS_TRUNCATE_GUARD
                audit_guard_rows = inventory["audit_logs_truncate_guard"]
                assert len(audit_guard_rows) == 1
                audit_guard = audit_guard_rows[0]
                assert audit_guard["table_name"] == audit_table
                assert audit_guard["trigger_name"] == audit_trigger_name
                assert audit_guard["enabled_mode"] in {"O", "A"}
                assert audit_guard["trigger_type"] == 34
                assert audit_guard["function_schema"] == "public"
                assert audit_guard["function_name"] == "fip_audit_logs_append_only"
                assert audit_guard["return_type"] == "trigger"
                assert audit_guard["security_definer"] is False
                assert report["summary"]["audit_logs_truncate_guard"] == 1
                close_run_guard_keys = {
                    (table_name, trigger_name)
                    for table_name, trigger_name, _, _ in CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS
                }
                observed_close_run_guards = {
                    (row["table_name"], row["trigger_name"]): row
                    for row in inventory["close_run_immutability_guard_triggers"]
                }
                assert close_run_guard_keys.issubset(observed_close_run_guards)
                expected_close_run_types = {
                    (table_name, trigger_name): required_type
                    for table_name, trigger_name, required_type, _
                    in CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS
                }
                assert all(
                    observed_close_run_guards[key]["enabled_mode"] in {"O", "A"}
                    and observed_close_run_guards[key]["trigger_type"] == expected_close_run_types[key]
                    and observed_close_run_guards[key]["function_schema"] == "public"
                    and observed_close_run_guards[key]["function_name"]
                    == "fip_reject_fiscal_period_close_run_mutation"
                    and observed_close_run_guards[key]["return_type"] == "trigger"
                    and observed_close_run_guards[key]["security_definer"] is False
                    for key in close_run_guard_keys
                )
                assert report["summary"]["close_run_immutability_guard_triggers"] == 4
                journal_reversal_guard_keys = {
                    (table_name, trigger_name)
                    for table_name, trigger_name, _, _ in JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS
                }
                observed_journal_reversal_guards = {
                    (row["table_name"], row["trigger_name"]): row
                    for row in inventory["journal_reversal_event_guard_triggers"]
                }
                assert journal_reversal_guard_keys.issubset(observed_journal_reversal_guards)
                expected_journal_reversal_types = {
                    (table_name, trigger_name): required_type
                    for table_name, trigger_name, required_type, _
                    in JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS
                }
                assert all(
                    observed_journal_reversal_guards[key]["enabled_mode"] in {"O", "A"}
                    and observed_journal_reversal_guards[key]["trigger_type"]
                    == expected_journal_reversal_types[key]
                    and observed_journal_reversal_guards[key]["function_schema"] == "public"
                    and observed_journal_reversal_guards[key]["function_name"]
                    == next(
                        function_name
                        for table_name, trigger_name, _, function_name
                        in JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS
                        if (table_name, trigger_name) == key
                    )
                    and observed_journal_reversal_guards[key]["return_type"] == "trigger"
                    and observed_journal_reversal_guards[key]["security_definer"] is False
                    for key in journal_reversal_guard_keys
                )
                assert report["summary"]["journal_reversal_event_guard_triggers"] == 2
                supplier_reconciliation_guard_keys = {
                    (table_name, trigger_name)
                    for table_name, trigger_name, _, _
                    in SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_TRIGGERS
                }
                observed_supplier_reconciliation_guards = {
                    (row["table_name"], row["trigger_name"]): row
                    for row in inventory[
                        "supplier_payment_reconciliation_event_immutability_guard_triggers"
                    ]
                }
                assert supplier_reconciliation_guard_keys.issubset(
                    observed_supplier_reconciliation_guards
                )
                expected_supplier_reconciliation_types = {
                    (table_name, trigger_name): required_type
                    for table_name, trigger_name, required_type, _
                    in SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_TRIGGERS
                }
                assert all(
                    observed_supplier_reconciliation_guards[key]["enabled_mode"] in {"O", "A"}
                    and observed_supplier_reconciliation_guards[key]["trigger_type"]
                    == expected_supplier_reconciliation_types[key]
                    and observed_supplier_reconciliation_guards[key]["function_schema"] == "public"
                    and observed_supplier_reconciliation_guards[key]["function_name"]
                    == "reject_supplier_payment_mutation"
                    and observed_supplier_reconciliation_guards[key]["return_type"] == "trigger"
                    and observed_supplier_reconciliation_guards[key]["security_definer"] is False
                    for key in supplier_reconciliation_guard_keys
                )
                assert (
                    report["summary"][
                        "supplier_payment_reconciliation_event_immutability_guard_triggers"
                    ] == 2
                )
                reconciliation_period_lock_keys = {
                    (table_name, trigger_name)
                    for table_name, trigger_name, _, _
                    in RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS
                }
                observed_period_lock_guards = {
                    (row["table_name"], row["trigger_name"]): row
                    for row in inventory["reconciliation_period_lock_guard_triggers"]
                }
                assert reconciliation_period_lock_keys.issubset(observed_period_lock_guards)
                expected_period_lock_types = {
                    (table_name, trigger_name): required_type
                    for table_name, trigger_name, required_type, _
                    in RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS
                }
                assert all(
                    observed_period_lock_guards[key]["enabled_mode"] in {"O", "A"}
                    and observed_period_lock_guards[key]["trigger_type"] == expected_period_lock_types[key]
                    and observed_period_lock_guards[key]["function_schema"] == "public"
                    and observed_period_lock_guards[key]["function_name"] == "fip_guard_reconciliation_period_lock"
                    and observed_period_lock_guards[key]["return_type"] == "trigger"
                    and observed_period_lock_guards[key]["security_definer"] is False
                    for key in reconciliation_period_lock_keys
                )
                assert report["summary"]["reconciliation_period_lock_guard_triggers"] == 4

                reconciliation_cross_domain_keys = {
                    (table_name, trigger_name)
                    for table_name, trigger_name, _, _, _ 
                    in RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS
                }
                observed_cross_domain_guards = {
                    (row["table_name"], row["trigger_name"]): row
                    for row in inventory["reconciliation_cross_domain_guard_triggers"]
                }
                assert reconciliation_cross_domain_keys == set(observed_cross_domain_guards)

                supplier_link_trigger_names = {
                    row["trigger_name"]
                    for row in inventory["supplier_payment_reconciliation_ledger_link_triggers"]
                    if not row["trigger_name"].startswith("RI_")
                }
                assert "trg_supplier_recon_ledger_link_cross_domain_guard" in supplier_link_trigger_names
                assert "trg_supplier_recon_ledger_links_no_truncate" in supplier_link_trigger_names
                assert "trg_supplier_payment_bank_reconciliation_ledger_link_z_cross_do" not in supplier_link_trigger_names
                assert "trg_supplier_payment_bank_reconciliation_ledger_links_no_trunca" not in supplier_link_trigger_names
                expected_cross_domain_types = {
                    (table_name, trigger_name): required_type
                    for table_name, trigger_name, required_type, _, _
                    in RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS
                }
                assert all(
                    observed_cross_domain_guards[key]["enabled_mode"] in {"O", "A"}
                    and observed_cross_domain_guards[key]["trigger_type"] == expected_cross_domain_types[key]
                    and observed_cross_domain_guards[key]["function_schema"] == "public"
                    and observed_cross_domain_guards[key]["return_type"] == "trigger"
                    and observed_cross_domain_guards[key]["security_definer"] is False
                    for key in reconciliation_cross_domain_keys
                )
                supplier_reversal_guard = observed_cross_domain_guards[
                    (
                        "supplier_payment_bank_reconciliation_events",
                        "trg_supplier_payment_reconciliation_linked_entry_reversal_guard",
                    )
                ]
                assert _normalize_trigger_when_condition(
                    supplier_reversal_guard["when_condition"]
                ) == "new.event_type='REVERSED'"
                assert report["summary"]["reconciliation_cross_domain_guard_triggers"] == 5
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



@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_treasury_source_guard_trigger() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for trigger-drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name = "bank_statement_imports"
    trigger_name = "trg_bank_statement_imports_no_truncate"

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "TREASURY_SOURCE_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()



@pytest.mark.asyncio
async def test_runtime_preflight_detects_treasury_trigger_function_body_drift() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for trigger-body drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    function_replaced = False
    try:
        # Keep the trigger, signature, language and SECURITY INVOKER mode
        # unchanged while replacing its guard body with a no-op implementation.
        await cleanup_connection.execute(
            """
            CREATE OR REPLACE FUNCTION public.fip_reject_treasury_source_truncate()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $fip$
            BEGIN
                RETURN NULL;
            END;
            $fip$;
            """
        )
        function_replaced = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "TREASURY_SOURCE_GUARD_FUNCTION_BODY_MISMATCH"
                )
                assert finding["severity"] == "critical"
                assert finding["object"] == "public.fip_reject_treasury_source_truncate"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if function_replaced:
                # Restore the exact body installed by migration 0061 even if
                # the assertion or runtime preflight fails.
                await cleanup_connection.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.fip_reject_treasury_source_truncate()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $fip$
                    BEGIN
                        RAISE EXCEPTION
                            'TRUNCATE is not allowed on protected Treasury source tables'
                            USING ERRCODE = '55000';
                    END;
                    $fip$;
                    """
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_filtered_treasury_source_guard_trigger() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for trigger-definition drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name = "treasury_bank_accounts"
    trigger_name = "trg_treasury_bank_account_config"

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    trigger_replaced = False
    try:
        await cleanup_connection.execute(
            f'DROP TRIGGER IF EXISTS "{trigger_name}" ON public."{table_name}"'
        )
        trigger_replaced = True
        # Keep the trigger name, event bit mask, timing, level and function
        # unchanged while adding an UPDATE OF filter and a false WHEN clause.
        await cleanup_connection.execute(
            """
            CREATE TRIGGER trg_treasury_bank_account_config
            BEFORE UPDATE OF bank_name OR DELETE ON public.treasury_bank_accounts
            FOR EACH ROW
            WHEN (false)
            EXECUTE FUNCTION public.fip_guard_treasury_bank_account_config();
            """
        )

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "TREASURY_SOURCE_GUARD_TRIGGER_FILTER_MISMATCH"
                    and item.get("object")
                    == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                observed = next(
                    row for row in inventory["treasury_source_guard_triggers"]
                    if row["table_name"] == table_name
                    and row["trigger_name"] == trigger_name
                )
                assert observed["update_column_count"] == 1
                assert observed["has_when_condition"] is True
                assert observed["trigger_argument_count"] == 0
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if trigger_replaced:
                await cleanup_connection.execute(
                    f'DROP TRIGGER IF EXISTS "{trigger_name}" ON public."{table_name}"'
                )
                await cleanup_connection.execute(
                    """
                    CREATE TRIGGER trg_treasury_bank_account_config
                    BEFORE UPDATE OR DELETE ON public.treasury_bank_accounts
                    FOR EACH ROW
                    EXECUTE FUNCTION public.fip_guard_treasury_bank_account_config();
                    """
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()



@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_ledger_postings_row_guard() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for ledger row-trigger drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name, trigger_name, _, _ = LEDGER_POSTINGS_ROW_GUARD_TRIGGERS[0]

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "LEDGER_POSTINGS_ROW_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_ledger_postings_row_guard_function_body_drift() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for ledger row-function drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    function_replaced = False
    try:
        await cleanup_connection.execute(
            """
            CREATE OR REPLACE FUNCTION public.fip_ledger_postings_append_only()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $fip$
            BEGIN
                RETURN NULL;
            END;
            $fip$;
            """
        )
        function_replaced = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "LEDGER_POSTINGS_ROW_GUARD_FUNCTION_BODY_MISMATCH"
                    and item.get("object") == "public.fip_ledger_postings_append_only"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if function_replaced:
                await cleanup_connection.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.fip_ledger_postings_append_only()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $fip$
                    BEGIN
                        RAISE EXCEPTION 'ledger_postings is immutable; % is not permitted', TG_OP
                            USING ERRCODE = '55000';
                    END;
                    $fip$;
                    """
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_ledger_postings_truncate_guard() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for ledger trigger-drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name, trigger_name, _, _ = LEDGER_POSTINGS_TRUNCATE_GUARD

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "LEDGER_POSTINGS_TRUNCATE_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()

@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_audit_logs_truncate_guard() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for audit-log trigger-drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name, trigger_name, _, _ = AUDIT_LOGS_TRUNCATE_GUARD

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "AUDIT_LOGS_TRUNCATE_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_audit_log_guard_function_body_drift() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for audit-log function-drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    function_replaced = False
    try:
        await cleanup_connection.execute(
            """
            CREATE OR REPLACE FUNCTION public.fip_audit_logs_append_only()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $fip$
            BEGIN
                RETURN NULL;
            END;
            $fip$;
            """
        )
        function_replaced = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "AUDIT_LOGS_ROW_GUARD_FUNCTION_BODY_MISMATCH"
                    and item.get("object") == "public.fip_audit_logs_append_only"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if function_replaced:
                await cleanup_connection.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.fip_audit_logs_append_only()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $fip$
                    BEGIN
                        RAISE EXCEPTION 'audit_logs is append-only; % is not permitted', TG_OP
                            USING ERRCODE = '55000';
                    END;
                    $fip$;
                    """
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()

@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_audit_logs_row_guard() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for audit-log row-trigger drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name = "audit_logs"
    trigger_name = "trg_audit_logs_no_update"

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "AUDIT_LOGS_ROW_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()




@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_period_close_run_immutability_guard() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for period-close trigger drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name, trigger_name, _, _ = CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS[0]

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "CLOSE_RUN_IMMUTABILITY_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_period_close_run_immutability_function_body_drift() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for period-close function drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    function_replaced = False
    try:
        await cleanup_connection.execute(
            """
            CREATE OR REPLACE FUNCTION public.fip_reject_fiscal_period_close_run_mutation()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $fip$
            BEGIN
                RETURN NULL;
            END;
            $fip$;
            """
        )
        function_replaced = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "CLOSE_RUN_IMMUTABILITY_GUARD_FUNCTION_BODY_MISMATCH"
                    and item.get("object")
                    == "public.fip_reject_fiscal_period_close_run_mutation"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if function_replaced:
                await cleanup_connection.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.fip_reject_fiscal_period_close_run_mutation()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $fip$
                    BEGIN
                        RAISE EXCEPTION '% is immutable', TG_TABLE_NAME
                            USING ERRCODE = '55000';
                        RETURN NULL;
                    END;
                    $fip$;
                    """
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_journal_reversal_event_guard() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for journal-reversal trigger drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name, trigger_name, _, _ = JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS[0]

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "JOURNAL_REVERSAL_EVENT_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_journal_reversal_truncate_function_body_drift() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for journal-reversal function drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    function_replaced = False
    try:
        await cleanup_connection.execute(
            """
            CREATE OR REPLACE FUNCTION public.fip_reject_journal_reversal_event_truncate()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $fip$
            BEGIN
                RETURN NULL;
            END;
            $fip$;
            """
        )
        function_replaced = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "JOURNAL_REVERSAL_EVENT_GUARD_FUNCTION_BODY_MISMATCH"
                    and item.get("object")
                    == "public.fip_reject_journal_reversal_event_truncate"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if function_replaced:
                await cleanup_connection.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.fip_reject_journal_reversal_event_truncate()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $fip$
BEGIN
            RAISE EXCEPTION 'Journal reversal events are append-only; TRUNCATE is not permitted'
                USING ERRCODE = '55000';
        END;
                    $fip$;
                    """
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()



@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_supplier_reconciliation_immutability_guard() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for supplier reconciliation trigger-drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name = "supplier_payment_bank_reconciliation_events"
    trigger_name = "trg_supplier_payment_bank_reconciliation_events_append_only"

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"]
                    == "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()



@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_supplier_reconciliation_ledger_link_immutability_guard() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for supplier reconciliation ledger-link trigger-drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name, trigger_name, _, _ = SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_TRIGGERS[0]

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"]
                    == "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_supplier_reconciliation_mutation_function_body_drift() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for supplier reconciliation function-drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    function_replaced = False
    try:
        await cleanup_connection.execute(
            """
            CREATE OR REPLACE FUNCTION public.reject_supplier_payment_mutation()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $fip$
            BEGIN
                RETURN NULL;
            END;
            $fip$;
            """
        )
        function_replaced = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"]
                    == "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_FUNCTION_BODY_MISMATCH"
                    and item.get("object") == "public.reject_supplier_payment_mutation"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if function_replaced:
                await cleanup_connection.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.reject_supplier_payment_mutation()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $fip$
                    BEGIN
                        RAISE EXCEPTION '% is append-only', TG_TABLE_NAME
                            USING ERRCODE = '55000';
                    END;
                    $fip$;
                    """
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()



@pytest.mark.asyncio
async def test_runtime_preflight_detects_supplier_reconciliation_ledger_link_mutation_function_body_drift() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for supplier reconciliation ledger-link function-drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    function_replaced = False
    try:
        await cleanup_connection.execute(
            """
            CREATE OR REPLACE FUNCTION public.fip_reject_supplier_payment_bank_reconciliation_ledger_link_mut()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $fip$
            BEGIN
                RETURN NULL;
            END;
            $fip$;
            """
        )
        function_replaced = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"]
                    == "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_FUNCTION_BODY_MISMATCH"
                    and item.get("object") == "public.fip_reject_supplier_payment_bank_reconciliation_ledger_link_mut"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if function_replaced:
                await cleanup_connection.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.fip_reject_supplier_payment_bank_reconciliation_ledger_link_mut()
                    RETURNS trigger
                    LANGUAGE plpgsql
                    AS $fip$
                    BEGIN
                        RAISE EXCEPTION 'Supplier payment bank reconciliation ledger links are append-only'
                            USING ERRCODE = '55000';
                    END;
                    $fip$;
                    """
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_supplier_reconciliation_events_reject_privileged_truncate() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for TRUNCATE guard verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    child_table = "supplier_payment_bank_reconciliation_ledger_links"
    child_truncate_trigger = "trg_supplier_recon_ledger_links_no_truncate"
    child_guard_disabled = False
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                runtime_can_truncate = await connection.scalar(
                    text(
                        "SELECT has_table_privilege("
                        "current_user, "
                        "'public.supplier_payment_bank_reconciliation_events', "
                        "'TRUNCATE')"
                    )
                )
                assert runtime_can_truncate is False
            finally:
                if transaction.is_active:
                    await transaction.rollback()

        # The immutable ledger-link table references this event table. Disable
        # only its own TRUNCATE guard so CASCADE reaches the event table's
        # trigger; the target guard must still reject the privileged command.
        await cleanup_connection.execute(
            f'ALTER TABLE public."{child_table}" DISABLE TRIGGER "{child_truncate_trigger}"'
        )
        child_guard_disabled = True

        before_count = await cleanup_connection.fetchval(
            "SELECT COUNT(*) FROM public.supplier_payment_bank_reconciliation_events"
        )
        before_link_count = await cleanup_connection.fetchval(
            "SELECT COUNT(*) FROM public.supplier_payment_bank_reconciliation_ledger_links"
        )
        with pytest.raises(asyncpg.PostgresError) as denied:
            await cleanup_connection.execute(
                "TRUNCATE TABLE public.supplier_payment_bank_reconciliation_events CASCADE"
            )
        assert denied.value.sqlstate == "55000"
        after_count = await cleanup_connection.fetchval(
            "SELECT COUNT(*) FROM public.supplier_payment_bank_reconciliation_events"
        )
        after_link_count = await cleanup_connection.fetchval(
            "SELECT COUNT(*) FROM public.supplier_payment_bank_reconciliation_ledger_links"
        )
        assert after_count == before_count
        assert after_link_count == before_link_count
    finally:
        try:
            if child_guard_disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{child_table}" ENABLE TRIGGER "{child_truncate_trigger}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_a_disabled_reconciliation_period_lock_guard() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for reconciliation period-lock trigger drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name, trigger_name, _, _ = RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS[0]

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "RECONCILIATION_PERIOD_LOCK_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_reconciliation_period_lock_function_body_drift() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for reconciliation period-lock function drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    original_definition = None
    try:
        original_definition = await cleanup_connection.fetchval(
            "SELECT pg_get_functiondef('public.fip_guard_reconciliation_period_lock()'::regprocedure)"
        )
        assert original_definition

        await cleanup_connection.execute(
            """
            CREATE OR REPLACE FUNCTION public.fip_guard_reconciliation_period_lock()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $fip$
            BEGIN
                RETURN NEW;
            END;
            $fip$;
            """
        )

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "RECONCILIATION_PERIOD_LOCK_GUARD_FUNCTION_BODY_MISMATCH"
                    and item.get("object") == "public.fip_guard_reconciliation_period_lock"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if original_definition:
                await cleanup_connection.execute(original_definition)
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("guard_index", (0, 1))
async def test_runtime_preflight_detects_a_disabled_reconciliation_cross_domain_guard(
    guard_index: int,
) -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for reconciliation cross-domain trigger drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name, trigger_name, _, _, _ = RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS[guard_index]

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    disabled = False
    try:
        await cleanup_connection.execute(
            f'ALTER TABLE public."{table_name}" DISABLE TRIGGER "{trigger_name}"'
        )
        disabled = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_NOT_ENABLED"
                    and item.get("object") == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if disabled:
                await cleanup_connection.execute(
                    f'ALTER TABLE public."{table_name}" ENABLE TRIGGER "{trigger_name}"'
                )
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "function_name",
    (
        "fip_guard_reconciliation_reversal_link_status",
        "fip_guard_cross_domain_reconciliation_ledger_link",
        "fip_guard_supplier_reconciliation_linked_entry_reversal",
        "fip_guard_customer_reconciliation_source_evidence",
    ),
)
async def test_runtime_preflight_detects_reconciliation_cross_domain_function_body_drift(
    function_name: str,
) -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for reconciliation cross-domain function drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    original_definition = None
    try:
        original_definition = await cleanup_connection.fetchval(
            f"SELECT pg_get_functiondef('public.{function_name}()'::regprocedure)"
        )
        assert original_definition

        await cleanup_connection.execute(
            f"""
            CREATE OR REPLACE FUNCTION public.{function_name}()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $fip$
            BEGIN
                RETURN NEW;
            END;
            $fip$;
            """
        )

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_FUNCTION_BODY_MISMATCH"
                    and item.get("object") == f"public.{function_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if original_definition:
                await cleanup_connection.execute(original_definition)
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_runtime_preflight_detects_supplier_reversal_when_predicate_drift() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for reconciliation WHEN-predicate drift verification"
        )

    username = os.getenv("POSTGRES_USER", "fip_user")
    password = os.getenv("POSTGRES_PASSWORD", "fip_password")
    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    table_name = "supplier_payment_bank_reconciliation_events"
    trigger_name = "trg_supplier_payment_reconciliation_linked_entry_reversal_guard"

    cleanup_connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    engine = create_async_engine(
        URL.create(
            "postgresql+asyncpg",
            username=username,
            password=password,
            host=server,
            port=port,
            database=database,
        ),
        pool_pre_ping=True,
    )
    original_definition = None
    replaced = False
    try:
        original_definition = await cleanup_connection.fetchval(
            """
            SELECT pg_get_triggerdef(trigger_row.oid)
              FROM pg_trigger AS trigger_row
              JOIN pg_class AS relation ON relation.oid = trigger_row.tgrelid
              JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace
             WHERE namespace.nspname = 'public'
               AND relation.relname = $1
               AND trigger_row.tgname = $2
               AND NOT trigger_row.tgisinternal
            """,
            table_name,
            trigger_name,
        )
        assert original_definition

        await cleanup_connection.execute(
            f'DROP TRIGGER "{trigger_name}" ON public."{table_name}"'
        )
        await cleanup_connection.execute(
            f"""
            CREATE TRIGGER "{trigger_name}"
            BEFORE INSERT ON public."{table_name}"
            FOR EACH ROW WHEN (NEW.event_type = 'CONFIRMED')
            EXECUTE FUNCTION public.fip_guard_supplier_reconciliation_linked_entry_reversal()
            """
        )
        replaced = True

        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=username,
                )
                report = build_runtime_preflight_report(inventory)

                assert report["status"] == "FAIL"
                finding = next(
                    item for item in report["findings"]
                    if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_FILTER_MISMATCH"
                    and item.get("object")
                    == f"public.{table_name}.{trigger_name}"
                )
                assert finding["severity"] == "critical"
                assert await connection.scalar(text("SHOW transaction_read_only")) == "on"
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        try:
            if replaced:
                await cleanup_connection.execute(
                    f'DROP TRIGGER IF EXISTS "{trigger_name}" ON public."{table_name}"'
                )
            if original_definition:
                await cleanup_connection.execute(original_definition)
        finally:
            await cleanup_connection.close()
            await engine.dispose()


@pytest.mark.asyncio
async def test_supplier_reconciliation_ledger_links_reject_privileged_truncate() -> None:
    server = os.getenv("POSTGRES_SERVER")
    cleanup_user = os.getenv("POSTGRES_CLEANUP_USER")
    cleanup_password = os.getenv("POSTGRES_CLEANUP_PASSWORD")
    if not server or not cleanup_user or not cleanup_password:
        pytest.skip(
            "Privileged PostgreSQL credentials are required for supplier ledger-link TRUNCATE guard verification"
        )

    port = int(os.getenv("POSTGRES_PORT", "5432"))
    database = os.getenv("POSTGRES_DB", "fip_db")
    connection = await asyncpg.connect(
        host=server,
        port=port,
        user=cleanup_user,
        password=cleanup_password,
        database=database,
    )
    try:
        before_count = await connection.fetchval(
            "SELECT COUNT(*) FROM public.supplier_payment_bank_reconciliation_ledger_links"
        )
        assert before_count == 0, (
            "The privileged TRUNCATE contract must run only against an empty CI ledger-link table"
        )
        with pytest.raises(asyncpg.PostgresError) as denied:
            await connection.execute(
                "TRUNCATE TABLE public.supplier_payment_bank_reconciliation_ledger_links"
            )
        assert denied.value.sqlstate == "55000"
        after_count = await connection.fetchval(
            "SELECT COUNT(*) FROM public.supplier_payment_bank_reconciliation_ledger_links"
        )
        assert after_count == before_count
    finally:
        await connection.close()
