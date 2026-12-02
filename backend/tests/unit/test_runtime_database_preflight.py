"""Pure policy tests for the PostgreSQL runtime preflight report."""

from copy import deepcopy

from app.db.runtime_role_preflight import (
    CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS,
    JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS,
    RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS,
    RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS,
    RECONCILIATION_CROSS_DOMAIN_FUNCTION_SOURCES,
    _normalize_trigger_when_condition,
    _extract_trigger_when_condition,
    SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_TRIGGERS,
    SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_TRIGGERS,
    _normalize_trigger_function_source,
    _render_text,
    build_runtime_preflight_report,
)


def _inventory() -> dict:
    inventory = {
        "expected_role": "fip_user",
        "role": {
            "database_name": "fip_db",
            "current_role": "fip_user",
            "session_role": "fip_user",
            "current_schema": "public",
            "server_version": "15.0",
            "rolcanlogin": True,
            "rolsuper": False,
            "rolbypassrls": False,
            "rolcreaterole": False,
            "rolcreatedb": False,
            "rolreplication": False,
            "can_connect": True,
        },
        "memberships": [],
        "database": {
            "database_name": "fip_db",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "can_create": False,
            "can_connect": True,
            "can_create_temp": True,
        },
        "schemas": [
            {
                "schema_name": "public",
                "owner_role": "pg_database_owner",
                "member_of_owner": False,
                "can_use": True,
                "can_create": False,
            }
        ],
        "relations": [
            {
                "schema_name": "public",
                "object_name": "fiscal_period_close_runs",
                "object_kind": "r",
                "owner_role": "fip_migrator",
                "member_of_owner": False,
                "can_truncate": False,
                "can_create_trigger": False,
            },
            {
                "schema_name": "public",
                "object_name": "fiscal_period_close_run_events",
                "object_kind": "r",
                "owner_role": "fip_migrator",
                "member_of_owner": False,
                "can_truncate": False,
                "can_create_trigger": False,
            },
        ],
        "sequences": [],
        "routines": [],
        "types": [],
        "extensions": [],
        "default_privileges": [],
        "default_function_privileges": [],
        "trigger_routines": [],
        "event_trigger_routines": [],
        "treasury_source_guard_triggers": [
            {
                "table_name": "treasury_bank_accounts",
                "trigger_name": "trg_treasury_bank_account_config",
                "function_schema": "public",
                "function_name": "fip_guard_treasury_bank_account_config",
                "return_type": "trigger",
                "security_definer": False,
                "enabled_mode": "O",
                "trigger_type": 27,
                "is_internal": False,
            },
            {
                "table_name": "bank_statement_imports",
                "trigger_name": "trg_bank_imports_immutable",
                "function_schema": "public",
                "function_name": "fip_reject_bank_source_mutation",
                "return_type": "trigger",
                "security_definer": False,
                "enabled_mode": "O",
                "trigger_type": 27,
                "is_internal": False,
            },
            {
                "table_name": "bank_transactions",
                "trigger_name": "trg_bank_transactions_immutable",
                "function_schema": "public",
                "function_name": "fip_reject_bank_source_mutation",
                "return_type": "trigger",
                "security_definer": False,
                "enabled_mode": "O",
                "trigger_type": 27,
                "is_internal": False,
            },
            {
                "table_name": "bank_statement_import_lines",
                "trigger_name": "trg_bank_import_lines_immutable",
                "function_schema": "public",
                "function_name": "fip_reject_bank_source_mutation",
                "return_type": "trigger",
                "security_definer": False,
                "enabled_mode": "O",
                "trigger_type": 27,
                "is_internal": False,
            },
            {
                "table_name": "treasury_bank_accounts",
                "trigger_name": "trg_treasury_bank_accounts_no_truncate",
                "function_schema": "public",
                "function_name": "fip_reject_treasury_source_truncate",
                "return_type": "trigger",
                "security_definer": False,
                "enabled_mode": "O",
                "trigger_type": 34,
                "is_internal": False,
            },
            {
                "table_name": "bank_statement_imports",
                "trigger_name": "trg_bank_statement_imports_no_truncate",
                "function_schema": "public",
                "function_name": "fip_reject_treasury_source_truncate",
                "return_type": "trigger",
                "security_definer": False,
                "enabled_mode": "O",
                "trigger_type": 34,
                "is_internal": False,
            },
            {
                "table_name": "bank_transactions",
                "trigger_name": "trg_bank_transactions_no_truncate",
                "function_schema": "public",
                "function_name": "fip_reject_treasury_source_truncate",
                "return_type": "trigger",
                "security_definer": False,
                "enabled_mode": "O",
                "trigger_type": 34,
                "is_internal": False,
            },
            {
                "table_name": "bank_statement_import_lines",
                "trigger_name": "trg_bank_statement_import_lines_no_truncate",
                "function_schema": "public",
                "function_name": "fip_reject_treasury_source_truncate",
                "return_type": "trigger",
                "security_definer": False,
                "enabled_mode": "O",
                "trigger_type": 34,
                "is_internal": False,
            },
        ],
        "protected_tables": [
            {
                "table_name": "fiscal_period_close_runs",
                "can_select": True,
                "can_insert": True,
                "can_update": False,
                "can_update_any_column": False,
                "can_delete": False,
                "can_truncate": False,
                "can_create_trigger": False,
            },
            {
                "table_name": "fiscal_period_close_run_events",
                "can_select": True,
                "can_insert": True,
                "can_update": False,
                "can_update_any_column": False,
                "can_delete": False,
                "can_truncate": False,
                "can_create_trigger": False,
            },
        ],
    }

    function_sources = {
        "fip_guard_treasury_bank_account_config": " ".join(
            """
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION 'Treasury bank account profiles cannot be deleted'
                        USING ERRCODE = '55000';
                END IF;
                IF NEW.organization_id IS DISTINCT FROM OLD.organization_id
                   OR NEW.ledger_account_id IS DISTINCT FROM OLD.ledger_account_id
                   OR NEW.bank_name IS DISTINCT FROM OLD.bank_name
                   OR NEW.account_name IS DISTINCT FROM OLD.account_name
                   OR NEW.currency_code IS DISTINCT FROM OLD.currency_code
                   OR NEW.created_by IS DISTINCT FROM OLD.created_by THEN
                    RAISE EXCEPTION 'Treasury bank account identity and currency are immutable'
                        USING ERRCODE = '55000';
                END IF;
                RETURN NEW;
            END;
            """.split()
        ),
        "fip_reject_bank_source_mutation": " ".join(
            """
            BEGIN
                RAISE EXCEPTION '% is append-only; create a new source record instead', TG_TABLE_NAME
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
        "fip_reject_treasury_source_truncate": " ".join(
            """
            BEGIN
                RAISE EXCEPTION
                    'TRUNCATE is not allowed on protected Treasury source tables'
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
        "fip_ledger_postings_append_only": " ".join(
            """
            BEGIN
                RAISE EXCEPTION 'ledger_postings is immutable; % is not permitted', TG_OP
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
        "fip_reject_ledger_postings_truncate": " ".join(
            """
            BEGIN
                RAISE EXCEPTION
                    'TRUNCATE is not allowed on immutable ledger postings'
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
        "fip_audit_logs_append_only": " ".join(
            """
            BEGIN
                RAISE EXCEPTION 'audit_logs is append-only; % is not permitted', TG_OP
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
        "fip_reject_fiscal_period_close_run_mutation": " ".join(
            """
            BEGIN
                RAISE EXCEPTION '% is immutable', TG_TABLE_NAME
                    USING ERRCODE = '55000';
                RETURN NULL;
            END;
            """.split()
        ),

        "fip_guard_journal_entry_reversal_event": " ".join(
            """
DECLARE
            v_period_id text;
            v_period_status text;
            v_journal_status text;
            v_journal_creator text;
            v_last_sequence integer;
            v_last_event_type text;
            v_last_request_id text;
            v_last_actor_id text;
            v_actor_active boolean;
            v_actor_superuser boolean;
            v_membership_active boolean;
            v_membership_role text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Journal reversal events are append-only'
                    USING ERRCODE = '55000';
            END IF;

            SELECT fiscal_period_id, status::text, created_by
              INTO v_period_id, v_journal_status, v_journal_creator
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.journal_entry_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Journal reversal source entry not found'
                    USING ERRCODE = '23503';
            END IF;

            -- All reversal lifecycle operations serialize on period -> journal.
            SELECT status::text
              INTO v_period_status
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id
               AND id = v_period_id
             FOR UPDATE;
            IF NOT FOUND OR v_period_status <> 'OPEN' THEN
                RAISE EXCEPTION 'Journal reversal requests and decisions require an open fiscal period'
                    USING ERRCODE = '23514';
            END IF;

            SELECT status::text, created_by
              INTO v_journal_status, v_journal_creator
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.journal_entry_id
             FOR UPDATE;
            IF NOT FOUND OR v_journal_status <> 'POSTED' THEN
                RAISE EXCEPTION 'Only a POSTED journal can enter the reversal approval lifecycle'
                    USING ERRCODE = '23514';
            END IF;

            SELECT sequence_number, event_type, request_id, actor_id
              INTO v_last_sequence, v_last_event_type, v_last_request_id, v_last_actor_id
              FROM journal_entry_reversal_events
             WHERE organization_id = NEW.organization_id
               AND journal_entry_id = NEW.journal_entry_id
             ORDER BY sequence_number DESC
             LIMIT 1;

            IF NEW.sequence_number <> coalesce(v_last_sequence, 0) + 1 THEN
                RAISE EXCEPTION 'Journal reversal event sequence is not contiguous'
                    USING ERRCODE = '23514';
            END IF;
            IF length(btrim(NEW.request_id)) = 0 OR length(btrim(NEW.reason)) = 0 THEN
                RAISE EXCEPTION 'Journal reversal events require a request identifier and reason'
                    USING ERRCODE = '23514';
            END IF;

            SELECT is_active, is_superuser
              INTO v_actor_active, v_actor_superuser
              FROM users
             WHERE id = NEW.actor_id
             FOR SHARE;
            IF NOT FOUND OR NOT v_actor_active THEN
                RAISE EXCEPTION 'Journal reversal actor must be an active user'
                    USING ERRCODE = '23514';
            END IF;

            IF NOT coalesce(v_actor_superuser, false) THEN
                SELECT is_active, role::text
                  INTO v_membership_active, v_membership_role
                  FROM organization_memberships
                 WHERE organization_id = NEW.organization_id
                   AND user_id = NEW.actor_id
                 FOR SHARE;
                IF NOT FOUND OR NOT v_membership_active THEN
                    RAISE EXCEPTION 'Journal reversal actor must be an active organization member'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.event_type = 'REVERSAL_REQUESTED' THEN
                IF v_last_event_type IS NOT NULL AND v_last_event_type <> 'REVERSAL_REJECTED' THEN
                    RAISE EXCEPTION 'A journal reversal request is already pending or approved'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id = v_journal_creator THEN
                    RAISE EXCEPTION 'Journal creator cannot request reversal of the same journal'
                        USING ERRCODE = '23514';
                END IF;
                IF v_last_request_id IS NOT NULL AND NEW.request_id = v_last_request_id THEN
                    RAISE EXCEPTION 'A new journal reversal request must use a new request identifier'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT coalesce(v_actor_superuser, false)
                   AND v_membership_role NOT IN ('ACCOUNTANT', 'OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Only an accountant or administrator may request a journal reversal'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.event_type IN ('REVERSAL_APPROVED', 'REVERSAL_REJECTED') THEN
                IF v_last_event_type IS DISTINCT FROM 'REVERSAL_REQUESTED'
                   OR NEW.request_id IS DISTINCT FROM v_last_request_id THEN
                    RAISE EXCEPTION 'A journal reversal decision must resolve the current request'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id IN (v_journal_creator, v_last_actor_id) THEN
                    RAISE EXCEPTION 'Reversal decision maker must differ from the journal creator and requester'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT coalesce(v_actor_superuser, false)
                   AND v_membership_role NOT IN ('MANAGER', 'OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Only a manager or administrator may decide a journal reversal'
                        USING ERRCODE = '23514';
                END IF;
            ELSE
                RAISE EXCEPTION 'Unsupported journal reversal event type'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
            """.split()
        ),
        "fip_reject_journal_reversal_event_truncate": " ".join(
            """
BEGIN
            RAISE EXCEPTION 'Journal reversal events are append-only; TRUNCATE is not permitted'
                USING ERRCODE = '55000';
        END;
            """.split()
        ),
        "reject_supplier_payment_mutation": " ".join(
            """
BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = '55000';
        END;
            """.split()
        ),
        "fip_reject_supplier_payment_bank_reconciliation_ledger_link_mut": " ".join(
            """
BEGIN
            RAISE EXCEPTION 'Supplier payment bank reconciliation ledger links are append-only'
                USING ERRCODE = '55000';
        END;
            """.split()
        ),
        "fip_guard_reconciliation_period_lock": " ".join(
            """
DECLARE
            v_bank_transaction_id text;
            v_transaction_date date;
        BEGIN
            IF TG_TABLE_NAME IN (
                'bank_reconciliation_events',
                'supplier_payment_bank_reconciliation_events'
            ) THEN
                v_bank_transaction_id := NEW.bank_transaction_id;
            ELSIF TG_TABLE_NAME = 'bank_reconciliation_ledger_links' THEN
                SELECT bank_transaction_id
                  INTO v_bank_transaction_id
                  FROM bank_reconciliation_events
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.reconciliation_event_id;
            ELSIF TG_TABLE_NAME = 'supplier_payment_bank_reconciliation_ledger_links' THEN
                SELECT bank_transaction_id
                  INTO v_bank_transaction_id
                  FROM supplier_payment_bank_reconciliation_events
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.reconciliation_event_id;
            ELSE
                RAISE EXCEPTION 'Unsupported reconciliation period-lock trigger table'
                    USING ERRCODE = '55000';
            END IF;

            IF v_bank_transaction_id IS NULL THEN
                RAISE EXCEPTION 'Reconciliation source event for period lock was not found'
                    USING ERRCODE = '23503';
            END IF;

            SELECT transaction_date
              INTO v_transaction_date
              FROM bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = v_bank_transaction_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Bank transaction for reconciliation period lock was not found'
                    USING ERRCODE = '23503';
            END IF;

            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[v_transaction_date]
            );
            RETURN NEW;
        END;
            """.split()
        ),

        "fip_guard_reconciliation_reversal_link_status": " ".join(
            """
            DECLARE
                v_latest_link bank_reconciliation_ledger_links%ROWTYPE;
                v_has_link boolean;
                v_linked_entry_status text;
            BEGIN
                IF NEW.event_type <> 'REVERSED' THEN
                    RETURN NEW;
                END IF;

                -- Use the same bank-movement serialization root as both application services.
                PERFORM 1
                  FROM bank_transactions
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.bank_transaction_id
                 FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Reconciliation bank transaction is not available in this tenant'
                        USING ERRCODE = '23514';
                END IF;

                SELECT * INTO v_latest_link
                  FROM bank_reconciliation_ledger_links
                 WHERE organization_id = NEW.organization_id
                   AND reconciliation_event_id = NEW.previous_event_id
                 ORDER BY link_sequence DESC
                 LIMIT 1
                 FOR UPDATE;
                v_has_link := FOUND;

                IF v_has_link THEN
                    SELECT status::text
                      INTO v_linked_entry_status
                      FROM journal_entries
                     WHERE organization_id = NEW.organization_id
                       AND id = v_latest_link.journal_entry_id
                     FOR UPDATE;

                    IF NOT FOUND OR v_linked_entry_status IS DISTINCT FROM 'REVERSED' THEN
                        RAISE EXCEPTION 'Linked journal entry must be reversed before reconciliation reversal'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;

                RETURN NEW;
            END;
            """.split()
        ),
        "fip_guard_cross_domain_reconciliation_ledger_link": " ".join(
            """
            DECLARE
                v_entry_id text;
            BEGIN
                SELECT id INTO v_entry_id
                  FROM journal_entries
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.journal_entry_id
                 FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Journal entry is not available in this tenant'
                        USING ERRCODE = '23514';
                END IF;

                IF TG_TABLE_NAME = 'bank_reconciliation_ledger_links' THEN
                    IF EXISTS (
                        SELECT 1
                          FROM supplier_payment_bank_reconciliation_ledger_links
                         WHERE organization_id = NEW.organization_id
                           AND journal_entry_id = NEW.journal_entry_id
                    ) THEN
                        RAISE EXCEPTION 'Journal entry is already linked to a supplier reconciliation'
                            USING ERRCODE = '23505';
                    END IF;
                ELSE
                    IF EXISTS (
                        SELECT 1
                          FROM bank_reconciliation_ledger_links
                         WHERE organization_id = NEW.organization_id
                           AND journal_entry_id = NEW.journal_entry_id
                    ) THEN
                        RAISE EXCEPTION 'Journal entry is already linked to a customer reconciliation'
                            USING ERRCODE = '23505';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            """.split()
        ),
        "fip_guard_supplier_reconciliation_linked_entry_reversal": " ".join(
            """
            DECLARE
                v_latest_link supplier_payment_bank_reconciliation_ledger_links%ROWTYPE;
                v_entry_status text;
            BEGIN
                SELECT * INTO v_latest_link
                  FROM supplier_payment_bank_reconciliation_ledger_links
                 WHERE organization_id = NEW.organization_id
                   AND reconciliation_event_id = NEW.previous_event_id
                 ORDER BY link_sequence DESC
                 LIMIT 1
                 FOR UPDATE;
                IF FOUND THEN
                    SELECT status::text INTO v_entry_status
                      FROM journal_entries
                     WHERE organization_id = NEW.organization_id
                       AND id = v_latest_link.journal_entry_id
                     FOR UPDATE;
                    IF v_entry_status IS DISTINCT FROM 'REVERSED' THEN
                        RAISE EXCEPTION 'Reverse the linked supplier journal entry before reversing its bank reconciliation'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            """.split()
        ),
    }
    # The new customer evidence guard is covered by the production preflight
    # registry; keep the existing independent snapshots for the older guards.
    function_sources["fip_guard_customer_reconciliation_source_evidence"] = (
        RECONCILIATION_CROSS_DOMAIN_FUNCTION_SOURCES[
            "fip_guard_customer_reconciliation_source_evidence"
        ]
    )

    for trigger in inventory["treasury_source_guard_triggers"]:
        trigger["function_language"] = "plpgsql"
        trigger["function_argument_count"] = 0
        trigger["function_source"] = function_sources[trigger["function_name"]]
        trigger["update_column_count"] = 0
        trigger["has_when_condition"] = False
        trigger["trigger_argument_count"] = 0
        trigger["trigger_argument_bytes"] = 0

    inventory["ledger_postings_row_guard_triggers"] = [
        {
            "table_name": "ledger_postings",
            "trigger_name": "trg_ledger_postings_no_update",
            "function_schema": "public",
            "function_name": "fip_ledger_postings_append_only",
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": 19,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources["fip_ledger_postings_append_only"],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        },
        {
            "table_name": "ledger_postings",
            "trigger_name": "trg_ledger_postings_no_delete",
            "function_schema": "public",
            "function_name": "fip_ledger_postings_append_only",
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": 11,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources["fip_ledger_postings_append_only"],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        },
    ]
    inventory["ledger_postings_truncate_guard"] = [
        {
            "table_name": "ledger_postings",
            "trigger_name": "trg_ledger_postings_no_truncate",
            "function_schema": "public",
            "function_name": "fip_reject_ledger_postings_truncate",
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": 34,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources["fip_reject_ledger_postings_truncate"],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        }
    ]
    inventory["audit_logs_row_guard_triggers"] = [
        {
            "table_name": "audit_logs",
            "trigger_name": "trg_audit_logs_no_update",
            "function_schema": "public",
            "function_name": "fip_audit_logs_append_only",
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": 19,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources["fip_audit_logs_append_only"],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        },
        {
            "table_name": "audit_logs",
            "trigger_name": "trg_audit_logs_no_delete",
            "function_schema": "public",
            "function_name": "fip_audit_logs_append_only",
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": 11,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources["fip_audit_logs_append_only"],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        },
    ]
    inventory["audit_logs_truncate_guard"] = [
        {
            "table_name": "audit_logs",
            "trigger_name": "trg_audit_logs_no_truncate",
            "function_schema": "public",
            "function_name": "fip_audit_logs_append_only",
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": 34,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources["fip_audit_logs_append_only"],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        }
    ]
    inventory["close_run_immutability_guard_triggers"] = [
        {
            "table_name": table_name,
            "trigger_name": trigger_name,
            "function_schema": "public",
            "function_name": function_name,
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": trigger_type,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources[function_name],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        }
        for table_name, trigger_name, trigger_type, function_name
        in CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS
    ]

    inventory["journal_reversal_event_guard_triggers"] = [
        {
            "table_name": table_name,
            "trigger_name": trigger_name,
            "function_schema": "public",
            "function_name": function_name,
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": trigger_type,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources[function_name],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        }
        for table_name, trigger_name, trigger_type, function_name
        in JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS
    ]
    inventory["supplier_payment_reconciliation_event_immutability_guard_triggers"] = [
        {
            "table_name": table_name,
            "trigger_name": trigger_name,
            "function_schema": "public",
            "function_name": function_name,
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": trigger_type,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources[function_name],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        }
        for table_name, trigger_name, trigger_type, function_name
        in SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_TRIGGERS
    ]
    inventory["supplier_payment_reconciliation_ledger_link_immutability_guard_triggers"] = [
        {
            "table_name": table_name,
            "trigger_name": trigger_name,
            "function_schema": "public",
            "function_name": function_name,
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": trigger_type,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources[function_name],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        }
        for table_name, trigger_name, trigger_type, function_name
        in SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_TRIGGERS
    ]
    inventory["reconciliation_period_lock_guard_triggers"] = [
        {
            "table_name": table_name,
            "trigger_name": trigger_name,
            "function_schema": "public",
            "function_name": function_name,
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": trigger_type,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources[function_name],
            "update_column_count": 0,
            "has_when_condition": False,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        }
        for table_name, trigger_name, trigger_type, function_name
        in RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS
    ]

    inventory["reconciliation_cross_domain_guard_triggers"] = [
        {
            "table_name": table_name,
            "trigger_name": trigger_name,
            "function_schema": "public",
            "function_name": function_name,
            "return_type": "trigger",
            "security_definer": False,
            "enabled_mode": "O",
            "trigger_type": trigger_type,
            "is_internal": False,
            "function_language": "plpgsql",
            "function_argument_count": 0,
            "function_source": function_sources[function_name],
            "update_column_count": 0,
            "has_when_condition": expected_when is not None,
            "when_condition": expected_when,
            "trigger_argument_count": 0,
            "trigger_argument_bytes": 0,
        }
        for table_name, trigger_name, trigger_type, function_name, expected_when
        in RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS
    ]
    return inventory


def test_clean_runtime_inventory_passes_without_mutating_or_provisioning() -> None:
    report = build_runtime_preflight_report(_inventory())

    assert report["status"] == "PASS"
    assert report["summary"]["critical"] == 0
    assert report["summary"]["warnings"] == 0
    assert report["database"]["current_role"] == "fip_user"
    assert report["findings"] == []
    assert report["summary"]["ledger_postings_row_guard_triggers"] == 2
    assert report["summary"]["close_run_immutability_guard_triggers"] == 4
    assert report["summary"]["journal_reversal_event_guard_triggers"] == 2
    assert report["summary"]["supplier_payment_reconciliation_event_immutability_guard_triggers"] == 2
    assert report["summary"]["supplier_payment_reconciliation_ledger_link_immutability_guard_triggers"] == 2
    assert report["summary"]["reconciliation_period_lock_guard_triggers"] == 4
    assert report["summary"]["reconciliation_cross_domain_guard_triggers"] == 5
    assert "4 period-close evidence immutability guards" in _render_text(report)
    assert "2 journal-reversal event guards" in _render_text(report)
    assert "2 supplier-payment reconciliation event immutability guards" in _render_text(report)
    assert "2 supplier-payment reconciliation ledger-link immutability guards" in _render_text(report)
    assert "4 reconciliation period-lock guards" in _render_text(report)
    assert "5 reconciliation cross-domain and source-evidence guards" in _render_text(report)


def test_preflight_fails_for_owner_membership_or_create_in_any_non_system_schema() -> None:
    inventory = _inventory()
    inventory["schemas"].append(
        {
            "schema_name": "reporting",
            "owner_role": "fip_migrator",
            "member_of_owner": True,
            "can_use": True,
            "can_create": True,
        }
    )

    report = build_runtime_preflight_report(inventory)
    codes = {finding["code"] for finding in report["findings"]}

    assert report["status"] == "FAIL"
    assert "SCHEMA_OWNER_ACCESS" in codes
    assert "SCHEMA_CREATE_PRIVILEGE" in codes


def test_preflight_fails_for_relation_trigger_truncate_and_sequence_update_rights() -> None:
    inventory = _inventory()
    inventory["relations"][0]["can_truncate"] = True
    inventory["relations"][1]["can_create_trigger"] = True
    inventory["sequences"].append(
        {
            "schema_name": "public",
            "sequence_name": "journal_entries_id_seq",
            "owner_role": "fip_migrator",
            "can_use": True,
            "can_select": True,
            "can_update": True,
        }
    )

    report = build_runtime_preflight_report(inventory)
    codes = {finding["code"] for finding in report["findings"]}

    assert report["status"] == "FAIL"
    assert "RELATION_TRUNCATE_PRIVILEGE" in codes
    assert "RELATION_TRIGGER_PRIVILEGE" in codes
    assert "SEQUENCE_UPDATE_PRIVILEGE" in codes


def test_preflight_fails_for_dangerous_default_acl_and_close_run_mutation_grant() -> None:
    inventory = _inventory()
    inventory["default_privileges"].append(
        {
            "schema_name": "public",
            "object_type": "S",
            "owner_role": "fip_migrator",
            "grantee": "fip_user",
            "privilege_type": "UPDATE",
            "is_grantable": False,
        }
    )
    inventory["protected_tables"][0]["can_update_any_column"] = True

    report = build_runtime_preflight_report(inventory)
    codes = {finding["code"] for finding in report["findings"]}

    assert report["status"] == "FAIL"
    assert "DANGEROUS_DEFAULT_PRIVILEGE" in codes
    assert "CLOSE_RUN_MUTATION_PRIVILEGE" in codes


def test_executable_security_definer_routine_is_reported_for_manual_review() -> None:
    inventory = _inventory()
    inventory["routines"].append(
        {
            "schema_name": "public",
            "routine_name": "reviewed_helper",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": True,
            "executable_by_runtime": True,
            "proconfig": ["search_path=pg_catalog, pg_temp"],
            "return_type": "integer",
        }
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "PASS_WITH_WARNINGS"
    assert report["summary"]["critical"] == 0
    assert report["summary"]["warnings"] == 1
    assert report["findings"][0]["code"] == "SECURITY_DEFINER_EXECUTABLE"


def test_security_definer_without_fixed_search_path_is_critical() -> None:
    inventory = _inventory()
    inventory["routines"].append(
        {
            "schema_name": "public",
            "routine_name": "unfixed_helper",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": True,
            "executable_by_runtime": True,
            "proconfig": None,
            "return_type": "integer",
        }
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert report["findings"][0]["severity"] == "critical"


def test_preflight_fails_when_role_identity_or_required_close_run_table_is_wrong() -> None:
    inventory = _inventory()
    inventory["role"]["session_role"] = "fip_migrator"
    inventory["protected_tables"].pop()

    report = build_runtime_preflight_report(inventory)
    codes = {finding["code"] for finding in report["findings"]}

    assert report["status"] == "FAIL"
    assert "ROLE_SWITCHING" in codes
    assert "CLOSE_RUN_TABLE_MISSING" in codes



def test_preflight_warns_about_implicit_or_explicit_future_function_execute_grants() -> None:
    inventory = _inventory()
    inventory["default_function_privileges"] = [
        {
            "schema_name": "public",
            "owner_role": "fip_migrator",
            "grantee": "PUBLIC",
            "privilege_type": "EXECUTE",
            "is_grantable": False,
            "has_global_default_acl": False,
            "has_schema_default_acl": False,
            "member_of_owner": False,
        },
        {
            "schema_name": "reporting",
            "owner_role": "reporting_owner",
            "grantee": "fip_function_callers",
            "privilege_type": "EXECUTE",
            "is_grantable": False,
            "has_global_default_acl": True,
            "has_schema_default_acl": True,
            "member_of_owner": False,
        },
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "PASS_WITH_WARNINGS"
    assert report["summary"]["default_function_execute_grants"] == 2
    assert report["summary"]["warnings"] == 2
    assert {finding["code"] for finding in report["findings"]} == {
        "DEFAULT_FUNCTION_EXECUTE"
    }


def test_preflight_fails_when_runtime_can_assume_future_function_owner() -> None:
    inventory = _inventory()
    inventory["default_function_privileges"] = [
        {
            "schema_name": "public",
            "owner_role": "fip_migrator",
            "grantee": "PUBLIC",
            "privilege_type": "EXECUTE",
            "is_grantable": False,
            "has_global_default_acl": False,
            "has_schema_default_acl": False,
            "member_of_owner": True,
        }
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "DEFAULT_FUNCTION_OWNER_ACCESS" in {
        finding["code"] for finding in report["findings"]
    }


def test_security_definer_rejects_public_and_requires_pg_catalog_first_and_temp_last() -> None:
    inventory = _inventory()
    inventory["routines"] = [
        {
            "schema_name": "public",
            "routine_name": "unsafe_helper",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": True,
            "executable_by_runtime": True,
            "proconfig": ["search_path=pg_catalog, public, pg_temp"],
            "return_type": "integer",
        }
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "SECURITY_DEFINER_UNSAFE_SEARCH_PATH"
    )
    assert finding["severity"] == "critical"


def test_security_definer_custom_schema_is_reviewed_and_must_not_be_runtime_writable() -> None:
    inventory = _inventory()
    inventory["schemas"].append(
        {
            "schema_name": "fip_private",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "can_use": True,
            "can_create": False,
        }
    )
    inventory["routines"] = [
        {
            "schema_name": "public",
            "routine_name": "private_helper",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": True,
            "executable_by_runtime": True,
            "proconfig": ["search_path=pg_catalog, fip_private, pg_temp"],
            "return_type": "integer",
        }
    ]

    report = build_runtime_preflight_report(inventory)
    assert report["status"] == "PASS_WITH_WARNINGS"
    assert "SECURITY_DEFINER_CUSTOM_SCHEMA_REVIEW" in {
        finding["code"] for finding in report["findings"]
    }

    inventory["schemas"][-1]["can_create"] = True
    report = build_runtime_preflight_report(inventory)
    assert report["status"] == "FAIL"
    assert "SECURITY_DEFINER_WRITABLE_SEARCH_PATH" in {
        finding["code"] for finding in report["findings"]
    }


def test_search_path_parser_handles_quoted_schema_names_with_commas() -> None:
    from app.db.runtime_role_preflight import _parse_search_path_setting

    assert _parse_search_path_setting(
        ['search_path=pg_catalog, "reporting, archive", pg_temp']
    ) == ["pg_catalog", "reporting, archive", "pg_temp"]
    assert _parse_search_path_setting(["search_path=pg_catalog, pg_temp,"]) is None


def test_security_definer_allows_trusted_schema_before_temp_without_explicit_catalog() -> None:
    inventory = _inventory()
    inventory["schemas"].append(
        {
            "schema_name": "fip_private",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "can_use": True,
            "can_create": False,
        }
    )
    inventory["routines"] = [
        {
            "schema_name": "public",
            "routine_name": "private_helper",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": True,
            "executable_by_runtime": True,
            "proconfig": ["search_path=fip_private, pg_temp"],
            "return_type": "integer",
        }
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "PASS_WITH_WARNINGS"
    assert "SECURITY_DEFINER_CUSTOM_SCHEMA_REVIEW" in {
        finding["code"] for finding in report["findings"]
    }


def test_preflight_checks_security_definer_trigger_functions_without_direct_execute() -> None:
    inventory = _inventory()
    inventory["routines"] = [
        {
            "routine_oid": 4242,
            "schema_name": "public",
            "routine_name": "unsafe_row_trigger",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": True,
            "executable_by_runtime": False,
            "proconfig": ["search_path=public, pg_temp"],
            "return_type": "trigger",
        }
    ]
    inventory["trigger_routines"] = [
        {
            "routine_oid": 4242,
            "table_schema": "public",
            "table_name": "journal_entries",
            "trigger_name": "journal_guard",
            "is_internal": False,
            "can_insert": True,
            "can_update": True,
            "can_delete": False,
            "can_truncate": False,
        }
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "SECURITY_DEFINER_UNSAFE_SEARCH_PATH"
    )
    assert "invoked by DML triggers" in finding["detail"]


def test_preflight_checks_enabled_security_definer_event_triggers() -> None:
    inventory = _inventory()
    inventory["routines"] = [
        {
            "routine_oid": 9898,
            "schema_name": "public",
            "routine_name": "unsafe_ddl_event",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": True,
            "executable_by_runtime": False,
            "proconfig": None,
            "return_type": "event_trigger",
        }
    ]
    inventory["event_trigger_routines"] = [
        {
            "routine_oid": 9898,
            "event_trigger_name": "audit_ddl",
            "enabled_mode": "O",
        }
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "SECURITY_DEFINER_UNPINNED_SEARCH_PATH"
    )
    assert "enabled event triggers" in finding["detail"]



def test_preflight_fails_when_runtime_can_execute_trigger_entry_points() -> None:
    inventory = _inventory()
    inventory["routines"] = [
        {
            "routine_oid": 4242,
            "schema_name": "public",
            "routine_name": "row_trigger_entry",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": False,
            "executable_by_runtime": True,
            "proconfig": None,
            "return_type": "trigger",
        },
        {
            "routine_oid": 9898,
            "schema_name": "public",
            "routine_name": "ddl_event_entry",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": False,
            "executable_by_runtime": True,
            "proconfig": None,
            "return_type": "event_trigger",
        },
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    findings = [
        finding for finding in report["findings"]
        if finding["code"] == "TRIGGER_ENTRYPOINT_EXECUTE"
    ]
    assert {finding["object"] for finding in findings} == {
        "public.row_trigger_entry",
        "public.ddl_event_entry",
    }



def test_preflight_fails_when_a_required_treasury_source_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["treasury_source_guard_triggers"] = [
        row
        for row in inventory["treasury_source_guard_triggers"]
        if row["trigger_name"] != "trg_bank_statement_imports_no_truncate"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "TREASURY_SOURCE_GUARD_MISSING"
    )
    assert finding["object"] == (
        "public.bank_statement_imports.trg_bank_statement_imports_no_truncate"
    )


def test_preflight_fails_when_a_treasury_source_guard_is_disabled_or_replica_only() -> None:
    for enabled_mode in ("D", "R"):
        inventory = _inventory()
        trigger = next(
            row for row in inventory["treasury_source_guard_triggers"]
            if row["trigger_name"] == "trg_bank_statement_imports_no_truncate"
        )
        trigger["enabled_mode"] = enabled_mode

        report = build_runtime_preflight_report(inventory)

        assert report["status"] == "FAIL"
        finding = next(
            item for item in report["findings"]
            if item["code"] == "TREASURY_SOURCE_GUARD_NOT_ENABLED"
        )
        assert finding["object"] == (
            "public.bank_statement_imports.trg_bank_statement_imports_no_truncate"
        )


def test_preflight_fails_when_a_treasury_source_guard_event_definition_changes() -> None:
    inventory = _inventory()
    trigger = next(
        row for row in inventory["treasury_source_guard_triggers"]
        if row["trigger_name"] == "trg_bank_imports_immutable"
    )
    # Adding INSERT while retaining UPDATE/DELETE must still be treated as drift.
    trigger["trigger_type"] = 31

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "TREASURY_SOURCE_GUARD_DEFINITION_MISMATCH"
    )
    assert finding["object"] == (
        "public.bank_statement_imports.trg_bank_imports_immutable"
    )



def test_preflight_fails_when_a_treasury_guard_function_target_changes() -> None:
    inventory = _inventory()
    trigger = next(
        row for row in inventory["treasury_source_guard_triggers"]
        if row["trigger_name"] == "trg_bank_statement_imports_no_truncate"
    )
    trigger["function_name"] = "replacement_noop_trigger"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "TREASURY_SOURCE_GUARD_FUNCTION_MISMATCH"
    )
    assert finding["object"] == (
        "public.bank_statement_imports.trg_bank_statement_imports_no_truncate"
    )

    trigger["function_name"] = "fip_reject_treasury_source_truncate"
    trigger["security_definer"] = True
    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "TREASURY_SOURCE_GUARD_FUNCTION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }



def test_preflight_fails_when_a_treasury_guard_function_body_changes() -> None:
    inventory = _inventory()
    trigger = next(
        row for row in inventory["treasury_source_guard_triggers"]
        if row["function_name"] == "fip_reject_treasury_source_truncate"
    )
    trigger["function_source"] = "BEGIN RETURN NULL; END;"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "TREASURY_SOURCE_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_reject_treasury_source_truncate"


def test_preflight_fails_when_a_treasury_guard_function_signature_or_language_changes() -> None:
    inventory = _inventory()
    trigger = next(
        row for row in inventory["treasury_source_guard_triggers"]
        if row["function_name"] == "fip_guard_treasury_bank_account_config"
    )
    trigger["function_language"] = "sql"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "TREASURY_SOURCE_GUARD_FUNCTION_BODY_MISMATCH" in {
        item["code"] for item in report["findings"]
    }

    trigger["function_language"] = "plpgsql"
    trigger["function_argument_count"] = 1
    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "TREASURY_SOURCE_GUARD_FUNCTION_BODY_MISMATCH" in {
        item["code"] for item in report["findings"]
    }



def test_trigger_source_normalizer_preserves_whitespace_inside_quoted_literals() -> None:
    assert _normalize_trigger_function_source(
        "BEGIN   RAISE EXCEPTION 'two  spaces';   END;"
    ) != _normalize_trigger_function_source(
        "BEGIN RAISE EXCEPTION 'two spaces'; END;"
    )
    assert _normalize_trigger_function_source(
        "BEGIN   RETURN   NEW;   END;"
    ) == _normalize_trigger_function_source(
        "BEGIN RETURN NEW; END;"
    )


def test_preflight_fails_when_a_treasury_guard_is_restricted_to_update_columns() -> None:
    inventory = _inventory()
    trigger = next(
        row for row in inventory["treasury_source_guard_triggers"]
        if row["trigger_name"] == "trg_treasury_bank_account_config"
    )
    trigger["update_column_count"] = 1

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "TREASURY_SOURCE_GUARD_TRIGGER_FILTER_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.treasury_bank_accounts.trg_treasury_bank_account_config"


def test_preflight_fails_when_a_treasury_guard_has_a_when_predicate() -> None:
    inventory = _inventory()
    trigger = next(
        row for row in inventory["treasury_source_guard_triggers"]
        if row["trigger_name"] == "trg_bank_imports_immutable"
    )
    trigger["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "TREASURY_SOURCE_GUARD_TRIGGER_FILTER_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_treasury_guard_has_trigger_arguments() -> None:
    inventory = _inventory()
    trigger = next(
        row for row in inventory["treasury_source_guard_triggers"]
        if row["trigger_name"] == "trg_bank_transactions_immutable"
    )
    trigger["trigger_argument_count"] = 1
    trigger["trigger_argument_bytes"] = 4

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "TREASURY_SOURCE_GUARD_TRIGGER_FILTER_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_ledger_postings_truncate_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["ledger_postings_truncate_guard"] = []

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "LEDGER_POSTINGS_TRUNCATE_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_ledger_postings_truncate_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["ledger_postings_truncate_guard"][0]["enabled_mode"] = "D"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "LEDGER_POSTINGS_TRUNCATE_GUARD_NOT_ENABLED" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_ledger_postings_truncate_guard_body_changes() -> None:
    inventory = _inventory()
    inventory["ledger_postings_truncate_guard"][0]["function_source"] = (
        "BEGIN RETURN NULL; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "LEDGER_POSTINGS_TRUNCATE_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_reject_ledger_postings_truncate"


def test_preflight_fails_when_ledger_postings_truncate_guard_definition_is_filtered() -> None:
    inventory = _inventory()
    inventory["ledger_postings_truncate_guard"][0]["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "LEDGER_POSTINGS_TRUNCATE_GUARD_FILTER_MISMATCH" in {
        item["code"] for item in report["findings"]
    }

def test_preflight_fails_when_a_ledger_postings_row_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["ledger_postings_row_guard_triggers"] = [
        row
        for row in inventory["ledger_postings_row_guard_triggers"]
        if row["trigger_name"] != "trg_ledger_postings_no_update"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "LEDGER_POSTINGS_ROW_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.ledger_postings.trg_ledger_postings_no_update"


def test_preflight_fails_when_a_ledger_postings_row_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["ledger_postings_row_guard_triggers"][0]["enabled_mode"] = "D"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "LEDGER_POSTINGS_ROW_GUARD_NOT_ENABLED" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_ledger_postings_row_guard_definition_changes() -> None:
    inventory = _inventory()
    inventory["ledger_postings_row_guard_triggers"][0]["trigger_type"] = 3

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "LEDGER_POSTINGS_ROW_GUARD_DEFINITION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_ledger_postings_row_guard_is_filtered() -> None:
    inventory = _inventory()
    inventory["ledger_postings_row_guard_triggers"][0]["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "LEDGER_POSTINGS_ROW_GUARD_FILTER_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_ledger_postings_row_guard_function_body_changes() -> None:
    inventory = _inventory()
    inventory["ledger_postings_row_guard_triggers"][0]["function_source"] = (
        "BEGIN RETURN NULL; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "LEDGER_POSTINGS_ROW_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_ledger_postings_append_only"


def test_preflight_fails_when_audit_logs_truncate_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["audit_logs_truncate_guard"] = []

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "AUDIT_LOGS_TRUNCATE_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.audit_logs.trg_audit_logs_no_truncate"


def test_preflight_fails_when_audit_logs_truncate_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["audit_logs_truncate_guard"][0]["enabled_mode"] = "D"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "AUDIT_LOGS_TRUNCATE_GUARD_NOT_ENABLED"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_audit_logs_truncate_guard_function_body_changes() -> None:
    inventory = _inventory()
    inventory["audit_logs_truncate_guard"][0]["function_source"] = (
        "BEGIN RETURN NULL; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "AUDIT_LOGS_TRUNCATE_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_audit_logs_append_only"


def test_preflight_fails_when_audit_logs_truncate_guard_definition_is_filtered() -> None:
    inventory = _inventory()
    inventory["audit_logs_truncate_guard"][0]["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "AUDIT_LOGS_TRUNCATE_GUARD_FILTER_MISMATCH"
    )
    assert finding["severity"] == "critical"

def test_preflight_fails_when_audit_logs_row_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["audit_logs_row_guard_triggers"] = [
        row
        for row in inventory["audit_logs_row_guard_triggers"]
        if row["trigger_name"] != "trg_audit_logs_no_delete"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "AUDIT_LOGS_ROW_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.audit_logs.trg_audit_logs_no_delete"


def test_preflight_fails_when_audit_logs_row_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["audit_logs_row_guard_triggers"][0]["enabled_mode"] = "R"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "AUDIT_LOGS_ROW_GUARD_NOT_ENABLED"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_audit_logs_row_guard_event_definition_changes() -> None:
    inventory = _inventory()
    inventory["audit_logs_row_guard_triggers"][0]["trigger_type"] = 31

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "AUDIT_LOGS_ROW_GUARD_DEFINITION_MISMATCH"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_audit_logs_row_guard_has_a_filter() -> None:
    inventory = _inventory()
    inventory["audit_logs_row_guard_triggers"][0]["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "AUDIT_LOGS_ROW_GUARD_FILTER_MISMATCH"
    )
    assert finding["severity"] == "critical"

def test_preflight_fails_when_audit_logs_row_guard_function_body_changes() -> None:
    inventory = _inventory()
    inventory["audit_logs_row_guard_triggers"][0]["function_source"] = (
        "BEGIN RETURN NULL; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "AUDIT_LOGS_ROW_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_audit_logs_append_only"




def test_preflight_fails_when_a_close_run_immutability_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["close_run_immutability_guard_triggers"] = [
        row
        for row in inventory["close_run_immutability_guard_triggers"]
        if row["trigger_name"] != "trg_fiscal_period_close_run_events_no_truncate"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "CLOSE_RUN_IMMUTABILITY_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == (
        "public.fiscal_period_close_run_events.trg_fiscal_period_close_run_events_no_truncate"
    )


def test_preflight_fails_when_a_close_run_immutability_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["close_run_immutability_guard_triggers"][0]["enabled_mode"] = "R"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "CLOSE_RUN_IMMUTABILITY_GUARD_NOT_ENABLED"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_a_close_run_immutability_guard_definition_changes() -> None:
    inventory = _inventory()
    inventory["close_run_immutability_guard_triggers"][0]["trigger_type"] = 19

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "CLOSE_RUN_IMMUTABILITY_GUARD_DEFINITION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_close_run_immutability_guard_has_filters() -> None:
    inventory = _inventory()
    inventory["close_run_immutability_guard_triggers"][0]["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "CLOSE_RUN_IMMUTABILITY_GUARD_FILTER_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_close_run_immutability_guard_function_target_changes() -> None:
    inventory = _inventory()
    inventory["close_run_immutability_guard_triggers"][0]["function_name"] = "replacement_noop"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "CLOSE_RUN_IMMUTABILITY_GUARD_FUNCTION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_close_run_immutability_function_body_changes() -> None:
    inventory = _inventory()
    inventory["close_run_immutability_guard_triggers"][0]["function_source"] = (
        "BEGIN RETURN NULL; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "CLOSE_RUN_IMMUTABILITY_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_reject_fiscal_period_close_run_mutation"


def test_preflight_fails_when_a_journal_reversal_event_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["journal_reversal_event_guard_triggers"] = [
        row
        for row in inventory["journal_reversal_event_guard_triggers"]
        if row["trigger_name"] != "trg_journal_reversal_event_no_truncate"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "JOURNAL_REVERSAL_EVENT_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == (
        "public.journal_entry_reversal_events.trg_journal_reversal_event_no_truncate"
    )


def test_preflight_fails_when_a_journal_reversal_event_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["journal_reversal_event_guard_triggers"][0]["enabled_mode"] = "R"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "JOURNAL_REVERSAL_EVENT_GUARD_NOT_ENABLED"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_a_journal_reversal_event_guard_definition_changes() -> None:
    inventory = _inventory()
    inventory["journal_reversal_event_guard_triggers"][0]["trigger_type"] = 27

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "JOURNAL_REVERSAL_EVENT_GUARD_DEFINITION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_journal_reversal_event_guard_has_filters() -> None:
    inventory = _inventory()
    inventory["journal_reversal_event_guard_triggers"][0]["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "JOURNAL_REVERSAL_EVENT_GUARD_FILTER_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_journal_reversal_event_guard_function_target_changes() -> None:
    inventory = _inventory()
    inventory["journal_reversal_event_guard_triggers"][0]["function_name"] = "replacement_noop"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "JOURNAL_REVERSAL_EVENT_GUARD_FUNCTION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_journal_reversal_event_guard_function_body_changes() -> None:
    inventory = _inventory()
    inventory["journal_reversal_event_guard_triggers"][0]["function_source"] = (
        "BEGIN RETURN NULL; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "JOURNAL_REVERSAL_EVENT_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_guard_journal_entry_reversal_event"




def test_preflight_fails_when_supplier_payment_reconciliation_event_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_event_immutability_guard_triggers"] = [
        row
        for row in inventory["supplier_payment_reconciliation_event_immutability_guard_triggers"]
        if row["trigger_name"] != "trg_supplier_payment_bank_reconciliation_events_no_truncate"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == (
        "public.supplier_payment_bank_reconciliation_events."
        "trg_supplier_payment_bank_reconciliation_events_no_truncate"
    )


def test_preflight_fails_when_supplier_payment_reconciliation_event_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_event_immutability_guard_triggers"][0]["enabled_mode"] = "D"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_NOT_ENABLED"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_supplier_payment_reconciliation_event_guard_definition_changes() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_event_immutability_guard_triggers"][0]["trigger_type"] = 19

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_DEFINITION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_supplier_payment_reconciliation_event_guard_has_a_filter() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_event_immutability_guard_triggers"][0]["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_FILTER_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_supplier_payment_reconciliation_event_mutation_function_body_changes() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_event_immutability_guard_triggers"][0]["function_source"] = (
        "BEGIN RETURN NULL; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.reject_supplier_payment_mutation"



def test_preflight_fails_when_supplier_payment_reconciliation_ledger_link_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_ledger_link_immutability_guard_triggers"] = [
        row
        for row in inventory["supplier_payment_reconciliation_ledger_link_immutability_guard_triggers"]
        if row["trigger_name"] != "trg_supplier_recon_ledger_links_no_truncate"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == (
        "public.supplier_payment_bank_reconciliation_ledger_links."
        "trg_supplier_recon_ledger_links_no_truncate"
    )


def test_preflight_fails_when_supplier_payment_reconciliation_ledger_link_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_ledger_link_immutability_guard_triggers"][0]["enabled_mode"] = "D"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_NOT_ENABLED"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_supplier_payment_reconciliation_ledger_link_guard_definition_changes() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_ledger_link_immutability_guard_triggers"][0]["trigger_type"] = 19

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_DEFINITION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_supplier_payment_reconciliation_ledger_link_guard_has_a_filter() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_ledger_link_immutability_guard_triggers"][0]["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_FILTER_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_supplier_payment_reconciliation_ledger_link_mutation_function_body_changes() -> None:
    inventory = _inventory()
    inventory["supplier_payment_reconciliation_ledger_link_immutability_guard_triggers"][0]["function_source"] = (
        "BEGIN RETURN NULL; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_reject_supplier_payment_bank_reconciliation_ledger_link_mut"


def test_preflight_fails_when_a_reconciliation_period_lock_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["reconciliation_period_lock_guard_triggers"] = [
        row
        for row in inventory["reconciliation_period_lock_guard_triggers"]
        if row["trigger_name"] != "trg_00_bank_reconciliation_event_period_lock"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "RECONCILIATION_PERIOD_LOCK_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == (
        "public.bank_reconciliation_events.trg_00_bank_reconciliation_event_period_lock"
    )


def test_preflight_fails_when_a_reconciliation_period_lock_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["reconciliation_period_lock_guard_triggers"][0]["enabled_mode"] = "D"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "RECONCILIATION_PERIOD_LOCK_GUARD_NOT_ENABLED" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_reconciliation_period_lock_guard_definition_changes() -> None:
    inventory = _inventory()
    inventory["reconciliation_period_lock_guard_triggers"][0]["trigger_type"] = 23

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "RECONCILIATION_PERIOD_LOCK_GUARD_DEFINITION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_reconciliation_period_lock_guard_has_a_filter() -> None:
    inventory = _inventory()
    inventory["reconciliation_period_lock_guard_triggers"][0]["has_when_condition"] = True

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "RECONCILIATION_PERIOD_LOCK_GUARD_FILTER_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_reconciliation_period_lock_function_target_changes() -> None:
    inventory = _inventory()
    inventory["reconciliation_period_lock_guard_triggers"][0]["function_name"] = "replacement_noop"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "RECONCILIATION_PERIOD_LOCK_GUARD_FUNCTION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_reconciliation_period_lock_function_body_changes() -> None:
    inventory = _inventory()
    inventory["reconciliation_period_lock_guard_triggers"][0]["function_source"] = (
        "BEGIN RETURN NEW; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "RECONCILIATION_PERIOD_LOCK_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_guard_reconciliation_period_lock"


def test_preflight_fails_when_a_reconciliation_cross_domain_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["reconciliation_cross_domain_guard_triggers"] = [
        row
        for row in inventory["reconciliation_cross_domain_guard_triggers"]
        if row["trigger_name"] != "trg_bank_reconciliation_event_guard_ledger_link"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_MISSING"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == (
        "public.bank_reconciliation_events.trg_bank_reconciliation_event_guard_ledger_link"
    )


def test_preflight_fails_when_a_reconciliation_cross_domain_guard_is_disabled() -> None:
    inventory = _inventory()
    inventory["reconciliation_cross_domain_guard_triggers"][0]["enabled_mode"] = "D"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "RECONCILIATION_CROSS_DOMAIN_GUARD_NOT_ENABLED" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_reconciliation_cross_domain_guard_definition_changes() -> None:
    inventory = _inventory()
    inventory["reconciliation_cross_domain_guard_triggers"][0]["trigger_type"] = 23

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "RECONCILIATION_CROSS_DOMAIN_GUARD_DEFINITION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_requires_the_exact_supplier_reversal_when_predicate() -> None:
    inventory = _inventory()
    trigger = next(
        row
        for row in inventory["reconciliation_cross_domain_guard_triggers"]
        if row["trigger_name"] == "trg_supplier_payment_reconciliation_linked_entry_reversal_guard"
    )
    trigger["when_condition"] = "event_type = 'CONFIRMED'"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_FILTER_MISMATCH"
        and item["object"].endswith("trg_supplier_payment_reconciliation_linked_entry_reversal_guard")
    )
    assert finding["severity"] == "critical"


def test_trigger_when_condition_normalization_preserves_new_qualifier_and_literal_case() -> None:
    assert _normalize_trigger_when_condition(
        "((NEW.event_type)::text = 'REVERSED'::text)"
    ) == "new.event_type='REVERSED'"
    assert _normalize_trigger_when_condition(
        "(new.event_type = 'CONFIRMED'::character varying(16))"
    ) == "new.event_type='CONFIRMED'"
    assert _normalize_trigger_when_condition(
        "new.event_type = 'REVERSED::TEXT (X)'::text"
    ) == "new.event_type='REVERSED::TEXT (X)'"
    assert _normalize_trigger_when_condition(
        "new.event_type = 'reversed'::text"
    ) != "new.event_type='REVERSED'"
    assert _normalize_trigger_when_condition(None) is None


def test_preflight_rejects_supplier_reversal_when_predicate_with_changed_literal_case() -> None:
    inventory = _inventory()
    trigger = next(
        row
        for row in inventory["reconciliation_cross_domain_guard_triggers"]
        if row["trigger_name"] == "trg_supplier_payment_reconciliation_linked_entry_reversal_guard"
    )
    trigger["when_condition"] = "new.event_type = 'reversed'"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_FILTER_MISMATCH"
        and item["object"].endswith("trg_supplier_payment_reconciliation_linked_entry_reversal_guard")
    )
    assert finding["severity"] == "critical"

def test_trigger_when_condition_is_extracted_from_deparsed_trigger_definition() -> None:
    definition = (
        "CREATE TRIGGER guard BEFORE INSERT ON public.events FOR EACH ROW "
        "WHEN (((new.event_type)::text = 'REVERSED'::text)) "
        "EXECUTE FUNCTION public.guard_function()"
    )

    assert _normalize_trigger_when_condition(
        _extract_trigger_when_condition(definition)
    ) == "new.event_type='REVERSED'"
    assert _extract_trigger_when_condition(
        "CREATE TRIGGER guard BEFORE INSERT ON public.events FOR EACH ROW "
        "EXECUTE FUNCTION public.guard_function()"
    ) is None


def test_preflight_fails_when_a_reconciliation_cross_domain_function_target_changes() -> None:
    inventory = _inventory()
    inventory["reconciliation_cross_domain_guard_triggers"][0]["function_name"] = "replacement_noop"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert "RECONCILIATION_CROSS_DOMAIN_GUARD_FUNCTION_MISMATCH" in {
        item["code"] for item in report["findings"]
    }


def test_preflight_fails_when_a_reconciliation_cross_domain_function_body_changes() -> None:
    inventory = _inventory()
    inventory["reconciliation_cross_domain_guard_triggers"][0]["function_source"] = (
        "BEGIN RETURN NEW; END;"
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_FUNCTION_BODY_MISMATCH"
    )
    assert finding["severity"] == "critical"
    assert finding["object"] == "public.fip_guard_reconciliation_reversal_link_status"




def test_preflight_fails_when_customer_reconciliation_source_evidence_guard_is_missing() -> None:
    inventory = _inventory()
    inventory["reconciliation_cross_domain_guard_triggers"] = [
        row
        for row in inventory["reconciliation_cross_domain_guard_triggers"]
        if row["trigger_name"] != "trg_01_bank_reconciliation_source_evidence_guard"
    ]

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_MISSING"
        and item["object"] == "public.bank_reconciliation_events.trg_01_bank_reconciliation_source_evidence_guard"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_customer_reconciliation_source_evidence_guard_is_disabled() -> None:
    inventory = _inventory()
    trigger = next(
        row
        for row in inventory["reconciliation_cross_domain_guard_triggers"]
        if row["trigger_name"] == "trg_01_bank_reconciliation_source_evidence_guard"
    )
    trigger["enabled_mode"] = "D"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_NOT_ENABLED"
        and item["object"] == "public.bank_reconciliation_events.trg_01_bank_reconciliation_source_evidence_guard"
    )
    assert finding["severity"] == "critical"


def test_preflight_fails_when_customer_reconciliation_source_evidence_function_body_changes() -> None:
    inventory = _inventory()
    trigger = next(
        row
        for row in inventory["reconciliation_cross_domain_guard_triggers"]
        if row["trigger_name"] == "trg_01_bank_reconciliation_source_evidence_guard"
    )
    trigger["function_source"] = "BEGIN RETURN NEW; END;"

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    finding = next(
        item for item in report["findings"]
        if item["code"] == "RECONCILIATION_CROSS_DOMAIN_GUARD_FUNCTION_BODY_MISMATCH"
        and item["object"] == "public.fip_guard_customer_reconciliation_source_evidence"
    )
    assert finding["severity"] == "critical"


def test_reconciliation_cross_domain_trigger_names_fit_postgresql_identifier_limit() -> None:
    assert all(
        len(trigger_name.encode("utf-8")) <= 63
        for _, trigger_name, _, _, _ in RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS
    )
