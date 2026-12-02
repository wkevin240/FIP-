"""Read-only pre-deployment audit for the PostgreSQL runtime identity.

Run with: python -m app.db.runtime_role_preflight --format json

The audit deliberately performs no provisioning, GRANT, REVOKE, DDL or DML.
It opens a read-only transaction and reports privilege/ownership risks that
must be reviewed before an existing database is connected to the API.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine

from app.core.config import settings


SYSTEM_SCHEMA_PATTERN = "^pg_"
PROTECTED_TABLES = (
    "fiscal_period_close_runs",
    "fiscal_period_close_run_events",
)

# pg_trigger.tgtype bit flags documented by PostgreSQL.
_TRIGGER_ROW = 1
_TRIGGER_BEFORE = 2
_TRIGGER_DELETE = 8
_TRIGGER_INSERT = 4
_TRIGGER_UPDATE = 16
_TRIGGER_TRUNCATE = 32

TREASURY_SOURCE_GUARD_TRIGGERS = (
    (
        "treasury_bank_accounts",
        "trg_treasury_bank_account_config",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE | _TRIGGER_DELETE,
        "fip_guard_treasury_bank_account_config",
    ),
    (
        "bank_statement_imports",
        "trg_bank_imports_immutable",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE | _TRIGGER_DELETE,
        "fip_reject_bank_source_mutation",
    ),
    (
        "bank_transactions",
        "trg_bank_transactions_immutable",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE | _TRIGGER_DELETE,
        "fip_reject_bank_source_mutation",
    ),
    (
        "bank_statement_import_lines",
        "trg_bank_import_lines_immutable",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE | _TRIGGER_DELETE,
        "fip_reject_bank_source_mutation",
    ),
    (
        "treasury_bank_accounts",
        "trg_treasury_bank_accounts_no_truncate",
        _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
        "fip_reject_treasury_source_truncate",
    ),
    (
        "bank_statement_imports",
        "trg_bank_statement_imports_no_truncate",
        _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
        "fip_reject_treasury_source_truncate",
    ),
    (
        "bank_transactions",
        "trg_bank_transactions_no_truncate",
        _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
        "fip_reject_treasury_source_truncate",
    ),
    (
        "bank_statement_import_lines",
        "trg_bank_statement_import_lines_no_truncate",
        _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
        "fip_reject_treasury_source_truncate",
    ),
)

LEDGER_POSTINGS_ROW_GUARD_TRIGGERS = (
    (
        "ledger_postings",
        "trg_ledger_postings_no_update",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE,
        "fip_ledger_postings_append_only",
    ),
    (
        "ledger_postings",
        "trg_ledger_postings_no_delete",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_DELETE,
        "fip_ledger_postings_append_only",
    ),
)

LEDGER_POSTINGS_TRUNCATE_GUARD = (
    "ledger_postings",
    "trg_ledger_postings_no_truncate",
    _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
    "fip_reject_ledger_postings_truncate",
)

AUDIT_LOGS_ROW_GUARD_TRIGGERS = (
    (
        "audit_logs",
        "trg_audit_logs_no_update",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE,
        "fip_audit_logs_append_only",
    ),
    (
        "audit_logs",
        "trg_audit_logs_no_delete",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_DELETE,
        "fip_audit_logs_append_only",
    ),
)

AUDIT_LOGS_TRUNCATE_GUARD = (
    "audit_logs",
    "trg_audit_logs_no_truncate",
    _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
    "fip_audit_logs_append_only",
)

CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS = (
    (
        "fiscal_period_close_runs",
        "trg_fiscal_period_close_runs_immutable",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE | _TRIGGER_DELETE,
        "fip_reject_fiscal_period_close_run_mutation",
    ),
    (
        "fiscal_period_close_runs",
        "trg_fiscal_period_close_runs_no_truncate",
        _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
        "fip_reject_fiscal_period_close_run_mutation",
    ),
    (
        "fiscal_period_close_run_events",
        "trg_fiscal_period_close_run_events_immutable",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE | _TRIGGER_DELETE,
        "fip_reject_fiscal_period_close_run_mutation",
    ),
    (
        "fiscal_period_close_run_events",
        "trg_fiscal_period_close_run_events_no_truncate",
        _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
        "fip_reject_fiscal_period_close_run_mutation",
    ),
)

JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS = (
    (
        "journal_entry_reversal_events",
        "trg_journal_entry_reversal_event_guard",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT | _TRIGGER_UPDATE | _TRIGGER_DELETE,
        "fip_guard_journal_entry_reversal_event",
    ),
    (
        "journal_entry_reversal_events",
        "trg_journal_reversal_event_no_truncate",
        _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
        "fip_reject_journal_reversal_event_truncate",
    ),
)

SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_TRIGGERS = (
    (
        "supplier_payment_bank_reconciliation_events",
        "trg_supplier_payment_bank_reconciliation_events_append_only",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE | _TRIGGER_DELETE,
        "reject_supplier_payment_mutation",
    ),
    (
        "supplier_payment_bank_reconciliation_events",
        "trg_supplier_payment_bank_reconciliation_events_no_truncate",
        _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
        "reject_supplier_payment_mutation",
    ),
)


SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_TRIGGERS = (
    (
        "supplier_payment_bank_reconciliation_ledger_links",
        "trg_supplier_payment_bank_reconciliation_ledger_links_immutable",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_UPDATE | _TRIGGER_DELETE,
        "fip_reject_supplier_payment_bank_reconciliation_ledger_link_mut",
    ),
    (
        "supplier_payment_bank_reconciliation_ledger_links",
        "trg_supplier_recon_ledger_links_no_truncate",
        _TRIGGER_BEFORE | _TRIGGER_TRUNCATE,
        "fip_reject_supplier_payment_bank_reconciliation_ledger_link_mut",
    ),
)


RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS = (
    (
        "bank_reconciliation_events",
        "trg_00_bank_reconciliation_event_period_lock",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT,
        "fip_guard_reconciliation_period_lock",
    ),
    (
        "supplier_payment_bank_reconciliation_events",
        "trg_00_supplier_payment_reconciliation_event_period_lock",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT,
        "fip_guard_reconciliation_period_lock",
    ),
    (
        "bank_reconciliation_ledger_links",
        "trg_00_bank_reconciliation_ledger_link_period_lock",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT,
        "fip_guard_reconciliation_period_lock",
    ),
    (
        "supplier_payment_bank_reconciliation_ledger_links",
        "trg_00_supplier_payment_reconciliation_ledger_link_period_lock",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT,
        "fip_guard_reconciliation_period_lock",
    ),
)

RECONCILIATION_PERIOD_LOCK_FUNCTION_SOURCE = " ".join(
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
)


RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS = (
    (
        "bank_reconciliation_events",
        "trg_bank_reconciliation_event_guard_ledger_link",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT,
        "fip_guard_reconciliation_reversal_link_status",
        None,
    ),
    (
        "bank_reconciliation_events",
        "trg_01_bank_reconciliation_source_evidence_guard",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT,
        "fip_guard_customer_reconciliation_source_evidence",
        None,
    ),
    (
        "bank_reconciliation_ledger_links",
        "trg_bank_reconciliation_ledger_link_z_cross_domain_guard",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT,
        "fip_guard_cross_domain_reconciliation_ledger_link",
        None,
    ),
    (
        "supplier_payment_bank_reconciliation_ledger_links",
        "trg_supplier_recon_ledger_link_cross_domain_guard",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT,
        "fip_guard_cross_domain_reconciliation_ledger_link",
        None,
    ),
    (
        "supplier_payment_bank_reconciliation_events",
        "trg_supplier_payment_reconciliation_linked_entry_reversal_guard",
        _TRIGGER_ROW | _TRIGGER_BEFORE | _TRIGGER_INSERT,
        "fip_guard_supplier_reconciliation_linked_entry_reversal",
        "new.event_type='REVERSED'",
    ),
)

RECONCILIATION_CROSS_DOMAIN_FUNCTION_SOURCES = {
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

# These normalized PL/pgSQL bodies are the reviewed implementations installed
# by migrations 20260911_0009, 20261129_0032, 20261129_0038, 20261130_0041,
# 20261201_0048-0049 and 20261202_0061-0064. Whitespace is ignored, but
# changing executable tokens or control flow is a critical preflight finding.
IMMUTABILITY_GUARD_FUNCTIONS = {
    "fip_guard_treasury_bank_account_config": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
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
    },
    "fip_reject_bank_source_mutation": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
            """
            BEGIN
                RAISE EXCEPTION '% is append-only; create a new source record instead', TG_TABLE_NAME
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
    },
    "fip_reject_treasury_source_truncate": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
            """
            BEGIN
                RAISE EXCEPTION
                    'TRUNCATE is not allowed on protected Treasury source tables'
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
    },
    "fip_ledger_postings_append_only": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
            """
            BEGIN
                RAISE EXCEPTION 'ledger_postings is immutable; % is not permitted', TG_OP
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
    },
    "fip_reject_ledger_postings_truncate": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
            """
            BEGIN
                RAISE EXCEPTION
                    'TRUNCATE is not allowed on immutable ledger postings'
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
    },
    "fip_audit_logs_append_only": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
            """
            BEGIN
                RAISE EXCEPTION 'audit_logs is append-only; % is not permitted', TG_OP
                    USING ERRCODE = '55000';
            END;
            """.split()
        ),
    },
    "fip_reject_fiscal_period_close_run_mutation": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
            """
            BEGIN
                RAISE EXCEPTION '% is immutable', TG_TABLE_NAME
                    USING ERRCODE = '55000';
                RETURN NULL;
            END;
            """.split()
        ),
    },
    "fip_guard_journal_entry_reversal_event": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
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
    },
    "fip_reject_journal_reversal_event_truncate": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
            """
BEGIN
            RAISE EXCEPTION 'Journal reversal events are append-only; TRUNCATE is not permitted'
                USING ERRCODE = '55000';
        END;
            """.split()
        ),
    },
    "reject_supplier_payment_mutation": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
            """
BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = '55000';
        END;
            """.split()
        ),
    },
    "fip_reject_supplier_payment_bank_reconciliation_ledger_link_mut": {
        "language": "plpgsql",
        "argument_count": 0,
        "source": " ".join(
            """
BEGIN
            RAISE EXCEPTION 'Supplier payment bank reconciliation ledger links are append-only'
                USING ERRCODE = '55000';
        END;
            """.split()
        ),
    },
    "fip_guard_customer_reconciliation_source_evidence": " ".join(
        """
        DECLARE
            v_transaction public.bank_transactions%ROWTYPE;
            v_receipt public.customer_receipts%ROWTYPE;
            v_bank_account public.treasury_bank_accounts%ROWTYPE;
            v_import public.bank_statement_imports%ROWTYPE;
            v_line public.bank_statement_import_lines%ROWTYPE;
        BEGIN
            IF NEW.event_type <> 'PROPOSED' THEN
                RETURN NEW;
            END IF;
        
            SELECT * INTO v_transaction
              FROM public.bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = NEW.bank_transaction_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer reconciliation source transaction is unavailable'
                    USING ERRCODE = '23514';
            END IF;
        
            -- Keep the shared event lock order: transaction, receipt, then bank account.
            SELECT * INTO v_receipt
              FROM public.customer_receipts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.receipt_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer reconciliation receipt is unavailable'
                    USING ERRCODE = '23514';
            END IF;
        
            SELECT * INTO v_bank_account
              FROM public.treasury_bank_accounts
             WHERE organization_id = NEW.organization_id
               AND id = v_transaction.treasury_bank_account_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Customer reconciliation bank account is unavailable'
                    USING ERRCODE = '23514';
            END IF;
        
            SELECT * INTO v_import
              FROM public.bank_statement_imports
             WHERE organization_id = NEW.organization_id
               AND id = v_transaction.source_import_id
               AND treasury_bank_account_id = v_transaction.treasury_bank_account_id
             FOR SHARE;
            IF NOT FOUND OR v_import.source_content IS NULL
               OR v_import.source_size_bytes IS DISTINCT FROM octet_length(v_import.source_content) THEN
                RAISE EXCEPTION 'Customer reconciliation requires retained original bank statement bytes'
                    USING ERRCODE = '23514';
            END IF;
        
            IF pg_catalog.encode(pg_catalog.sha256(v_import.source_content), 'hex')
               IS DISTINCT FROM v_import.content_hash THEN
                RAISE EXCEPTION 'Customer reconciliation source bytes do not match their SHA-256 digest'
                    USING ERRCODE = '23514';
            END IF;
        
            SELECT * INTO v_line
              FROM public.bank_statement_import_lines
             WHERE organization_id = NEW.organization_id
               AND statement_import_id = v_import.id
               AND bank_transaction_id = v_transaction.id
               AND external_id = v_transaction.external_id
             FOR SHARE;
            IF NOT FOUND
               OR v_line.status IS DISTINCT FROM 'IMPORTED'
               OR v_line.row_hash IS DISTINCT FROM v_transaction.row_hash
               OR v_line.line_number < 2 THEN
                RAISE EXCEPTION 'Customer reconciliation requires the exact imported source row'
                    USING ERRCODE = '23514';
            END IF;
        
            IF v_transaction.amount <= 0
               OR v_transaction.amount IS DISTINCT FROM v_receipt.amount
               OR v_transaction.transaction_date IS DISTINCT FROM v_receipt.receipt_date
               OR v_bank_account.currency_code IS DISTINCT FROM v_receipt.currency_code THEN
                RAISE EXCEPTION 'Customer receipt does not exactly match the bank movement amount, date and account currency'
                    USING ERRCODE = '23514';
            END IF;
        
            IF (
                COALESCE(
                    v_receipt.receipt_number = NULLIF(btrim(v_transaction.reference), ''),
                    FALSE
                )
                OR v_receipt.receipt_number = btrim(v_transaction.external_id)
            ) IS DISTINCT FROM (NEW.matching_basis = 'REFERENCE_AMOUNT_DATE') THEN
                RAISE EXCEPTION 'Customer reconciliation matching basis does not match the source reference'
                    USING ERRCODE = '23514';
            END IF;
        
            IF NEW.evidence_json::jsonb #>> '{bank,transaction_id}' IS DISTINCT FROM v_transaction.id
               OR NEW.evidence_json::jsonb #>> '{bank,source_import_id}' IS DISTINCT FROM v_import.id
               OR NEW.evidence_json::jsonb #>> '{bank,source_format_version}'
                    IS DISTINCT FROM v_import.format_version
               OR NEW.evidence_json::jsonb #>> '{bank,source_content_hash}'
                    IS DISTINCT FROM v_import.content_hash
               OR NEW.evidence_json::jsonb #>> '{bank,source_available}' IS DISTINCT FROM 'true'
               OR NEW.evidence_json::jsonb #>> '{bank,source_line_number}'
                    IS DISTINCT FROM v_line.line_number::text
               OR NEW.evidence_json::jsonb #>> '{bank,source_row_hash}'
                    IS DISTINCT FROM v_line.row_hash
               OR NEW.evidence_json::jsonb #>> '{bank,source_line_status}' IS DISTINCT FROM 'IMPORTED'
               OR NEW.evidence_json::jsonb #>> '{bank,transaction_date}'
                    IS DISTINCT FROM v_transaction.transaction_date::text
               OR NEW.evidence_json::jsonb #>> '{bank,amount}'
                    IS DISTINCT FROM v_transaction.amount::text
               OR NEW.evidence_json::jsonb #>> '{bank,currency_code}'
                    IS DISTINCT FROM v_bank_account.currency_code
               OR NEW.evidence_json::jsonb #>> '{bank,external_id}'
                    IS DISTINCT FROM v_transaction.external_id
               OR NEW.evidence_json::jsonb #>> '{bank,reference}'
                    IS DISTINCT FROM v_transaction.reference
               OR NEW.evidence_json::jsonb #>> '{receipt,receipt_id}'
                    IS DISTINCT FROM v_receipt.id
               OR NEW.evidence_json::jsonb #>> '{receipt,receipt_number}'
                    IS DISTINCT FROM v_receipt.receipt_number
               OR NEW.evidence_json::jsonb #>> '{receipt,customer_id}'
                    IS DISTINCT FROM v_receipt.customer_id
               OR NEW.evidence_json::jsonb #>> '{receipt,receipt_date}'
                    IS DISTINCT FROM v_receipt.receipt_date::text
               OR NEW.evidence_json::jsonb #>> '{receipt,amount}'
                    IS DISTINCT FROM v_receipt.amount::text
               OR NEW.evidence_json::jsonb #>> '{receipt,currency_code}'
                    IS DISTINCT FROM v_receipt.currency_code
               OR NEW.evidence_json::jsonb #>> '{verification,source_sha256_verified}' IS DISTINCT FROM 'true'
               OR NEW.evidence_json::jsonb #>> '{verification,source_line_provenance_verified}'
                    IS DISTINCT FROM 'true'
               OR NEW.evidence_json::jsonb #>> '{match_basis}'
                    IS DISTINCT FROM NEW.matching_basis THEN
                RAISE EXCEPTION
                    'Customer reconciliation evidence snapshot does not match the bank transaction and receipt'
                    USING ERRCODE = '23514';
            END IF;
        
            RETURN NEW;
        END;
        """.split()
    ),
}


def _normalize_trigger_function_source}


def _normalize_trigger_function_source(source: Any) -> str:
    """Collapse formatting whitespace without changing quoted SQL literals."""
    raw = str(source or "")
    normalized: list[str] = []
    quote: str | None = None
    pending_space = False
    index = 0

    while index < len(raw):
        character = raw[index]
        if quote is not None:
            normalized.append(character)
            if character == quote:
                if index + 1 < len(raw) and raw[index + 1] == quote:
                    normalized.append(raw[index + 1])
                    index += 2
                    continue
                quote = None
            index += 1
            continue

        if character.isspace():
            pending_space = True
            index += 1
            continue

        if pending_space and normalized:
            normalized.append(" ")
        pending_space = False
        normalized.append(character)
        if character in {"'", '"'}:
            quote = character
        index += 1

    return "".join(normalized).strip()


def _normalize_trigger_when_condition(source: Any) -> str | None:
    """Canonicalize a PostgreSQL WHEN expression without changing literals.

    PostgreSQL may add presentation-only casts and parentheses around a
    trigger predicate. Normalize those outside SQL string literals only.
    Identifiers and keywords are case-insensitive; literal values are not.
    """
    raw = str(source or "").strip()
    if not raw:
        return None

    parts = re.split(r"('(?:''|[^'])*')", raw)
    normalized: list[str] = []
    for part in parts:
        if part.startswith("'") and part.endswith("'"):
            normalized.append(part)
            continue
        part = re.sub(
            r"::(?:text|character varying(?:\(\d+\))?|varchar(?:\(\d+\))?)",
            "",
            part,
            flags=re.IGNORECASE,
        )
        normalized.append(re.sub(r"[\s()]", "", part).lower())
    return "".join(normalized)

def _extract_trigger_when_condition(trigger_definition: Any) -> str | None:
    """Extract the WHEN expression from PostgreSQL's deparsed trigger definition."""
    raw = str(trigger_definition or "")
    upper = raw.upper()
    when_index = upper.find(" WHEN ")
    execute_index = upper.rfind(" EXECUTE FUNCTION ")
    if when_index < 0 or execute_index <= when_index:
        return None
    return raw[when_index + len(" WHEN "):execute_index].strip()



async def _fetch_rows(
    connection: AsyncConnection | AsyncSession,
    statement: str,
    parameters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    result = await connection.execute(text(statement), parameters or {})
    return [dict(row) for row in result.mappings().all()]


async def collect_runtime_database_inventory(
    connection: AsyncConnection | AsyncSession,
    *,
    expected_role: str,
) -> dict[str, Any]:
    """Collect catalog evidence in a transaction that is forced read-only.

    SET TRANSACTION READ ONLY is intentionally the first database statement.
    Callers must provide a fresh transaction with no prior query or write.
    """
    await connection.execute(text("SET TRANSACTION READ ONLY"))
    await connection.execute(
        text("SET LOCAL statement_timeout = '15s'")
    )

    role_rows = await _fetch_rows(
        connection,
        """
        SELECT current_database() AS database_name,
               current_user AS current_role,
               session_user AS session_role,
               current_schema() AS current_schema,
               current_setting('server_version') AS server_version,
               role.rolcanlogin,
               role.rolsuper,
               role.rolbypassrls,
               role.rolcreaterole,
               role.rolcreatedb,
               role.rolreplication,
               has_database_privilege(
                   current_user, current_database(), 'CONNECT'
               ) AS can_connect
          FROM pg_roles AS role
         WHERE role.rolname = current_user
        """,
    )
    if not role_rows:
        raise RuntimeError("PostgreSQL did not expose the current runtime role")

    memberships = await _fetch_rows(
        connection,
        """
        SELECT role.rolname AS role_name,
               role.rolsuper,
               role.rolbypassrls,
               role.rolcreaterole,
               role.rolcreatedb,
               role.rolreplication
          FROM pg_roles AS role
         WHERE role.rolname <> current_user
           AND pg_has_role(current_user, role.oid, 'MEMBER')
         ORDER BY role.rolname
        """,
    )

    database_rows = await _fetch_rows(
        connection,
        """
        SELECT database.datname AS database_name,
               pg_get_userbyid(database.datdba) AS owner_role,
               pg_has_role(current_user, database.datdba, 'MEMBER') AS member_of_owner,
               has_database_privilege(
                   current_user, database.oid, 'CREATE'
               ) AS can_create,
               has_database_privilege(
                   current_user, database.oid, 'CONNECT'
               ) AS can_connect,
               has_database_privilege(
                   current_user, database.oid, 'TEMPORARY'
               ) AS can_create_temp
          FROM pg_database AS database
         WHERE database.datname = current_database()
        """,
    )

    schemas = await _fetch_rows(
        connection,
        """
        SELECT namespace.nspname AS schema_name,
               pg_get_userbyid(namespace.nspowner) AS owner_role,
               pg_has_role(current_user, namespace.nspowner, 'MEMBER') AS member_of_owner,
               has_schema_privilege(current_user, namespace.oid, 'USAGE') AS can_use,
               has_schema_privilege(current_user, namespace.oid, 'CREATE') AS can_create
          FROM pg_namespace AS namespace
         WHERE namespace.nspname !~ :system_schema_pattern
           AND namespace.nspname <> 'information_schema'
         ORDER BY namespace.nspname
        """,
        {"system_schema_pattern": SYSTEM_SCHEMA_PATTERN},
    )

    relations = await _fetch_rows(
        connection,
        """
        SELECT namespace.nspname AS schema_name,
               relation.relname AS object_name,
               relation.relkind::text AS object_kind,
               pg_get_userbyid(relation.relowner) AS owner_role,
               pg_has_role(current_user, relation.relowner, 'MEMBER') AS member_of_owner,
               CASE
                   WHEN relation.relkind IN ('r', 'p', 'v', 'm', 'f')
                   THEN has_table_privilege(current_user, relation.oid, 'TRUNCATE')
                   ELSE FALSE
               END AS can_truncate,
               CASE
                   WHEN relation.relkind IN ('r', 'p', 'v', 'm', 'f')
                   THEN has_table_privilege(current_user, relation.oid, 'TRIGGER')
                   ELSE FALSE
               END AS can_create_trigger
          FROM pg_class AS relation
          JOIN pg_namespace AS namespace
            ON namespace.oid = relation.relnamespace
         WHERE namespace.nspname !~ :system_schema_pattern
           AND namespace.nspname <> 'information_schema'
           AND relation.relkind IN ('r', 'p', 'v', 'm', 'S', 'f', 'i', 'I')
         ORDER BY namespace.nspname, relation.relname
        """,
        {"system_schema_pattern": SYSTEM_SCHEMA_PATTERN},
    )

    sequences = await _fetch_rows(
        connection,
        """
        SELECT namespace.nspname AS schema_name,
               relation.relname AS sequence_name,
               pg_get_userbyid(relation.relowner) AS owner_role,
               has_sequence_privilege(current_user, relation.oid, 'USAGE') AS can_use,
               has_sequence_privilege(current_user, relation.oid, 'SELECT') AS can_select,
               has_sequence_privilege(current_user, relation.oid, 'UPDATE') AS can_update
          FROM pg_class AS relation
          JOIN pg_namespace AS namespace
            ON namespace.oid = relation.relnamespace
         WHERE namespace.nspname !~ :system_schema_pattern
           AND namespace.nspname <> 'information_schema'
           AND relation.relkind = 'S'
         ORDER BY namespace.nspname, relation.relname
        """,
        {"system_schema_pattern": SYSTEM_SCHEMA_PATTERN},
    )

    routines = await _fetch_rows(
        connection,
        """
        SELECT procedure.oid AS routine_oid,
               namespace.nspname AS schema_name,
               procedure.proname AS routine_name,
               pg_get_userbyid(procedure.proowner) AS owner_role,
               pg_has_role(current_user, procedure.proowner, 'MEMBER') AS member_of_owner,
               procedure.prosecdef AS security_definer,
               has_function_privilege(
                   current_user, procedure.oid, 'EXECUTE'
               ) AS executable_by_runtime,
               procedure.proconfig,
               procedure.prorettype::regtype::text AS return_type
          FROM pg_proc AS procedure
          JOIN pg_namespace AS namespace
            ON namespace.oid = procedure.pronamespace
         WHERE namespace.nspname !~ :system_schema_pattern
           AND namespace.nspname <> 'information_schema'
         ORDER BY namespace.nspname, procedure.proname
        """,
        {"system_schema_pattern": SYSTEM_SCHEMA_PATTERN},
    )

    trigger_routines = await _fetch_rows(
        connection,
        """
        SELECT trigger_row.tgfoid AS routine_oid,
               namespace.nspname AS table_schema,
               relation.relname AS table_name,
               trigger_row.tgname AS trigger_name,
               trigger_row.tgisinternal AS is_internal,
               has_table_privilege(current_user, relation.oid, 'INSERT') AS can_insert,
               has_table_privilege(current_user, relation.oid, 'UPDATE') AS can_update,
               has_table_privilege(current_user, relation.oid, 'DELETE') AS can_delete,
               has_table_privilege(current_user, relation.oid, 'TRUNCATE') AS can_truncate
          FROM pg_trigger AS trigger_row
          JOIN pg_class AS relation
            ON relation.oid = trigger_row.tgrelid
          JOIN pg_namespace AS namespace
            ON namespace.oid = relation.relnamespace
         WHERE namespace.nspname !~ :system_schema_pattern
           AND namespace.nspname <> 'information_schema'
           AND (
               has_table_privilege(current_user, relation.oid, 'INSERT')
               OR has_table_privilege(current_user, relation.oid, 'UPDATE')
               OR has_table_privilege(current_user, relation.oid, 'DELETE')
               OR has_table_privilege(current_user, relation.oid, 'TRUNCATE')
           )
         ORDER BY namespace.nspname, relation.relname, trigger_row.tgname
        """,
        {"system_schema_pattern": SYSTEM_SCHEMA_PATTERN},
    )

    event_trigger_routines = await _fetch_rows(
        connection,
        """
        SELECT event_trigger.evtfoid AS routine_oid,
               event_trigger.evtname AS event_trigger_name,
               event_trigger.evtenabled AS enabled_mode
          FROM pg_event_trigger AS event_trigger
         WHERE event_trigger.evtenabled IN ('O', 'A')
         ORDER BY event_trigger.evtname
        """,
    )

    types = await _fetch_rows(
        connection,
        """
        SELECT namespace.nspname AS schema_name,
               type.typname AS type_name,
               pg_get_userbyid(type.typowner) AS owner_role,
               pg_has_role(current_user, type.typowner, 'MEMBER') AS member_of_owner
          FROM pg_type AS type
          JOIN pg_namespace AS namespace
            ON namespace.oid = type.typnamespace
         WHERE namespace.nspname !~ :system_schema_pattern
           AND namespace.nspname <> 'information_schema'
         ORDER BY namespace.nspname, type.typname
        """,
        {"system_schema_pattern": SYSTEM_SCHEMA_PATTERN},
    )

    extensions = await _fetch_rows(
        connection,
        """
        SELECT extension.extname AS extension_name,
               namespace.nspname AS schema_name,
               pg_get_userbyid(extension.extowner) AS owner_role,
               pg_has_role(current_user, extension.extowner, 'MEMBER') AS member_of_owner
          FROM pg_extension AS extension
          JOIN pg_namespace AS namespace
            ON namespace.oid = extension.extnamespace
         ORDER BY extension.extname
        """,
    )

    default_privileges = await _fetch_rows(
        connection,
        """
        SELECT coalesce(namespace.nspname, '<global>') AS schema_name,
               default_acl.defaclobjtype::text AS object_type,
               owner.rolname AS owner_role,
               CASE
                   WHEN expanded_acl.grantee = 0 THEN 'PUBLIC'
                   ELSE grantee.rolname
               END AS grantee,
               expanded_acl.privilege_type,
               expanded_acl.is_grantable,
               pg_has_role(current_user, default_acl.defaclrole, 'MEMBER') AS member_of_owner
          FROM pg_default_acl AS default_acl
          JOIN pg_roles AS owner
            ON owner.oid = default_acl.defaclrole
          LEFT JOIN pg_namespace AS namespace
            ON namespace.oid = default_acl.defaclnamespace
          CROSS JOIN LATERAL aclexplode(default_acl.defaclacl) AS expanded_acl
          LEFT JOIN pg_roles AS grantee
            ON grantee.oid = expanded_acl.grantee
         WHERE CASE
                   WHEN expanded_acl.grantee = 0 THEN TRUE
                   ELSE pg_has_role(current_user, expanded_acl.grantee, 'MEMBER')
               END
           AND (
                   (
                       default_acl.defaclobjtype = 'r'
                       AND expanded_acl.privilege_type IN ('TRUNCATE', 'TRIGGER')
                   )
                   OR (
                       default_acl.defaclobjtype = 'S'
                       AND expanded_acl.privilege_type = 'UPDATE'
                   )
               )
         ORDER BY schema_name, object_type, owner_role, grantee, privilege_type
        """,
    )

    default_function_privileges = await _fetch_rows(
        connection,
        """
        WITH creator_schemas AS (
            SELECT role.oid AS owner_oid,
                   role.rolname AS owner_role,
                   namespace.oid AS schema_oid,
                   namespace.nspname AS schema_name
              FROM pg_roles AS role
              CROSS JOIN pg_namespace AS namespace
             WHERE role.rolname !~ '^pg_'
               AND NOT role.rolsuper
               AND namespace.nspname !~ :system_schema_pattern
               AND namespace.nspname <> 'information_schema'
               AND has_schema_privilege(role.oid, namespace.oid, 'CREATE')
               AND has_schema_privilege(current_user, namespace.oid, 'USAGE')
        ),
        effective_defaults AS (
            SELECT creator.owner_role,
                   creator.schema_name,
                   creator.owner_oid,
                   (
                       COALESCE(
                           global_acl.defaclacl,
                           acldefault('f', creator.owner_oid)
                       )
                       || COALESCE(schema_acl.defaclacl, ARRAY[]::aclitem[])
                   ) AS effective_acl,
                   global_acl.defaclrole IS NOT NULL AS has_global_default_acl,
                   schema_acl.defaclrole IS NOT NULL AS has_schema_default_acl,
                   pg_has_role(
                       current_user, creator.owner_oid, 'MEMBER'
                   ) AS member_of_owner
              FROM creator_schemas AS creator
              LEFT JOIN pg_default_acl AS global_acl
                ON global_acl.defaclrole = creator.owner_oid
               AND global_acl.defaclnamespace = 0
               AND global_acl.defaclobjtype = 'f'
              LEFT JOIN pg_default_acl AS schema_acl
                ON schema_acl.defaclrole = creator.owner_oid
               AND schema_acl.defaclnamespace = creator.schema_oid
               AND schema_acl.defaclobjtype = 'f'
        )
        SELECT defaults.owner_role,
               defaults.schema_name,
               CASE
                   WHEN expanded_acl.grantee = 0 THEN 'PUBLIC'
                   ELSE grantee.rolname
               END AS grantee,
               expanded_acl.privilege_type,
               expanded_acl.is_grantable,
               defaults.has_global_default_acl,
               defaults.has_schema_default_acl,
               defaults.member_of_owner
          FROM effective_defaults AS defaults
          CROSS JOIN LATERAL aclexplode(defaults.effective_acl) AS expanded_acl
          LEFT JOIN pg_roles AS grantee
            ON grantee.oid = expanded_acl.grantee
         WHERE expanded_acl.privilege_type = 'EXECUTE'
           AND CASE
                   WHEN expanded_acl.grantee = 0 THEN TRUE
                   ELSE pg_has_role(
                       current_user, expanded_acl.grantee, 'MEMBER'
                   )
               END
         ORDER BY defaults.schema_name,
                  defaults.owner_role,
                  3
        """,
        {"system_schema_pattern": SYSTEM_SCHEMA_PATTERN},
    )

    protected_tables = await _fetch_rows(
        connection,
        """
        SELECT relation.relname AS table_name,
               has_table_privilege(current_user, relation.oid, 'SELECT') AS can_select,
               has_table_privilege(current_user, relation.oid, 'INSERT') AS can_insert,
               has_table_privilege(current_user, relation.oid, 'UPDATE') AS can_update,
               has_any_column_privilege(current_user, relation.oid, 'UPDATE')
                   AS can_update_any_column,
               has_table_privilege(current_user, relation.oid, 'DELETE') AS can_delete,
               has_table_privilege(current_user, relation.oid, 'TRUNCATE') AS can_truncate,
               has_table_privilege(current_user, relation.oid, 'TRIGGER') AS can_create_trigger
          FROM pg_class AS relation
          JOIN pg_namespace AS namespace
            ON namespace.oid = relation.relnamespace
         WHERE namespace.nspname = 'public'
           AND relation.relname IN (:runs_table, :events_table)
           AND relation.relkind IN ('r', 'p')
         ORDER BY relation.relname
        """,
        {
            "runs_table": PROTECTED_TABLES[0],
            "events_table": PROTECTED_TABLES[1],
        },
    )

    treasury_source_guard_triggers = await _fetch_rows(
        connection,
        """
        SELECT namespace.nspname AS table_schema,
               relation.relname AS table_name,
               trigger_row.tgname AS trigger_name,
               trigger_row.tgenabled::text AS enabled_mode,
               trigger_row.tgtype::int AS trigger_type,
               trigger_row.tgisinternal AS is_internal,
               routine_namespace.nspname AS function_schema,
               routine.proname AS function_name,
               routine.prorettype::regtype::text AS return_type,
               routine.prosecdef AS security_definer,
               routine.pronargs::int AS function_argument_count,
               routine.prosrc AS function_source,
               routine_language.lanname AS function_language,
               cardinality(trigger_row.tgattr)::int AS update_column_count,
               trigger_row.tgqual IS NOT NULL AS has_when_condition,
               pg_get_triggerdef(trigger_row.oid, true) AS trigger_definition,
               trigger_row.tgnargs::int AS trigger_argument_count,
               octet_length(trigger_row.tgargs)::int AS trigger_argument_bytes
          FROM pg_trigger AS trigger_row
          JOIN pg_class AS relation
            ON relation.oid = trigger_row.tgrelid
          JOIN pg_namespace AS namespace
            ON namespace.oid = relation.relnamespace
          JOIN pg_proc AS routine
            ON routine.oid = trigger_row.tgfoid
          JOIN pg_namespace AS routine_namespace
            ON routine_namespace.oid = routine.pronamespace
          JOIN pg_language AS routine_language
            ON routine_language.oid = routine.prolang
         WHERE namespace.nspname = 'public'
           AND relation.relname IN (
               'treasury_bank_accounts',
               'bank_statement_imports',
               'bank_transactions',
               'bank_statement_import_lines',
               'ledger_postings',
               'audit_logs',
               'fiscal_period_close_runs',
               'fiscal_period_close_run_events',
               'journal_entry_reversal_events',
               'supplier_payment_bank_reconciliation_events',
               'bank_reconciliation_events',
               'bank_reconciliation_ledger_links',
               'supplier_payment_bank_reconciliation_ledger_links'
           )
           AND NOT trigger_row.tgisinternal
         ORDER BY relation.relname, trigger_row.tgname
        """,
    )

    for trigger in treasury_source_guard_triggers:
        trigger["when_condition"] = _extract_trigger_when_condition(
            trigger.get("trigger_definition")
        )

    return {
        "expected_role": expected_role,
        "role": role_rows[0],
        "memberships": memberships,
        "database": database_rows[0] if database_rows else None,
        "schemas": schemas,
        "relations": relations,
        "sequences": sequences,
        "routines": routines,
        "trigger_routines": trigger_routines,
        "event_trigger_routines": event_trigger_routines,
        "types": types,
        "extensions": extensions,
        "default_privileges": default_privileges,
        "default_function_privileges": default_function_privileges,
        "protected_tables": protected_tables,
        "supplier_payment_reconciliation_ledger_link_triggers": [
            row
            for row in treasury_source_guard_triggers
            if row["table_name"] == "supplier_payment_bank_reconciliation_ledger_links"
        ],
        "treasury_source_guard_triggers": [
            row
            for row in treasury_source_guard_triggers
            if row["table_name"] not in {
                "ledger_postings",
                "audit_logs",
                "fiscal_period_close_runs",
                "fiscal_period_close_run_events",
                "journal_entry_reversal_events",
                "supplier_payment_bank_reconciliation_events",
                "bank_reconciliation_events",
                "bank_reconciliation_ledger_links",
                "supplier_payment_bank_reconciliation_ledger_links",
            }
        ],
        "ledger_postings_row_guard_triggers": [
            row
            for row in treasury_source_guard_triggers
            if (row["table_name"], row["trigger_name"])
            in {
                (table_name, trigger_name)
                for table_name, trigger_name, _, _ in LEDGER_POSTINGS_ROW_GUARD_TRIGGERS
            }
        ],
        "ledger_postings_truncate_guard": [
            row
            for row in treasury_source_guard_triggers
            if row["table_name"] == LEDGER_POSTINGS_TRUNCATE_GUARD[0]
            and row["trigger_name"] == LEDGER_POSTINGS_TRUNCATE_GUARD[1]
        ],
        "audit_logs_row_guard_triggers": [
            row
            for row in treasury_source_guard_triggers
            if (row["table_name"], row["trigger_name"])
            in {
                (table_name, trigger_name)
                for table_name, trigger_name, _, _ in AUDIT_LOGS_ROW_GUARD_TRIGGERS
            }
        ],
        "audit_logs_truncate_guard": [
            row
            for row in treasury_source_guard_triggers
            if row["table_name"] == AUDIT_LOGS_TRUNCATE_GUARD[0]
            and row["trigger_name"] == AUDIT_LOGS_TRUNCATE_GUARD[1]
        ],
        "close_run_immutability_guard_triggers": [
            row
            for row in treasury_source_guard_triggers
            if (row["table_name"], row["trigger_name"])
            in {
                (table_name, trigger_name)
                for table_name, trigger_name, _, _ in CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS
            }
        ],
        "journal_reversal_event_guard_triggers": [
            row
            for row in treasury_source_guard_triggers
            if (row["table_name"], row["trigger_name"])
            in {
                (table_name, trigger_name)
                for table_name, trigger_name, _, _ in JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS
            }
        ],
        "supplier_payment_reconciliation_event_immutability_guard_triggers": [
            row
            for row in treasury_source_guard_triggers
            if (row["table_name"], row["trigger_name"])
            in {
                (table_name, trigger_name)
                for table_name, trigger_name, _, _
                in SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_TRIGGERS
            }
        ],
        "supplier_payment_reconciliation_ledger_link_immutability_guard_triggers": [
            row
            for row in treasury_source_guard_triggers
            if (row["table_name"], row["trigger_name"])
            in {
                (table_name, trigger_name)
                for table_name, trigger_name, _, _
                in SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_TRIGGERS
            }
        ],
        "reconciliation_period_lock_guard_triggers": [
            row
            for row in treasury_source_guard_triggers
            if (row["table_name"], row["trigger_name"])
            in {
                (table_name, trigger_name)
                for table_name, trigger_name, _, _
                in RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS
            }
        ],        "reconciliation_cross_domain_guard_triggers": [
            row
            for row in treasury_source_guard_triggers
            if (row["table_name"], row["trigger_name"])
            in {
                (table_name, trigger_name)
                for table_name, trigger_name, _, _, _ in RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS
            }
        ],

    }


def _parse_search_path_setting(proconfig: Any) -> list[str] | None:
    """Parse a routine's stored search_path setting without guessing on malformed input."""
    values: list[str] = []
    for setting in proconfig or []:
        key, separator, value = str(setting).partition("=")
        if separator and key.strip().lower() == "search_path":
            values.append(value.strip())
    if len(values) != 1 or not values[0]:
        return None

    raw = values[0]
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    index = 0
    while index < len(raw):
        character = raw[index]
        if character == '"':
            current.append(character)
            if quoted and index + 1 < len(raw) and raw[index + 1] == '"':
                current.append(raw[index + 1])
                index += 2
                continue
            quoted = not quoted
        elif character == "," and not quoted:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(character)
        index += 1

    if quoted:
        return None
    parts.append("".join(current).strip())

    tokens: list[str] = []
    for part in parts:
        if not part:
            return None
        if part.startswith('"'):
            if not part.endswith('"') or len(part) < 2:
                return None
            inner = part[1:-1]
            identifier: list[str] = []
            cursor = 0
            while cursor < len(inner):
                if inner[cursor] == '"':
                    if cursor + 1 >= len(inner) or inner[cursor + 1] != '"':
                        return None
                    identifier.append('"')
                    cursor += 2
                else:
                    identifier.append(inner[cursor])
                    cursor += 1
            token = "".join(identifier)
        else:
            if '"' in part:
                return None
            token = part.lower()
        if not token:
            return None
        tokens.append(token)
    return tokens


def _security_definer_search_path_findings(
    routine: dict[str, Any],
    *,
    schemas: dict[str, dict[str, Any]],
    current_role: str | None,
) -> list[tuple[str, str, str]]:
    """Return conservative findings for an executable SECURITY DEFINER routine."""
    tokens = _parse_search_path_setting(routine.get("proconfig"))
    if tokens is None:
        return [
            (
                "SECURITY_DEFINER_UNPINNED_SEARCH_PATH",
                "critical",
                "The executable SECURITY DEFINER routine has no single parseable function-level search_path",
            )
        ]

    unsafe_reasons: list[str] = []
    if "pg_catalog" in tokens and (
        tokens[0] != "pg_catalog" or tokens.count("pg_catalog") != 1
    ):
        unsafe_reasons.append("when explicitly listed, pg_catalog must appear exactly once and first")
    if not tokens or tokens[-1] != "pg_temp" or tokens.count("pg_temp") != 1:
        unsafe_reasons.append("pg_temp must appear exactly once and last")
    if any(
        token in {"public", "$user"}
        or token.startswith("pg_temp_")
        or (token.startswith("pg_") and token not in {"pg_catalog", "pg_temp"})
        for token in tokens
    ):
        unsafe_reasons.append("public, $user and other pg_* schemas are not accepted in a SECURITY DEFINER search_path")

    if unsafe_reasons:
        return [
            (
                "SECURITY_DEFINER_UNSAFE_SEARCH_PATH",
                "critical",
                "; ".join(unsafe_reasons),
            )
        ]

    custom_schemas = [token for token in tokens if token not in {"pg_catalog", "pg_temp"}]
    review_schemas: list[str] = []
    for schema_name in custom_schemas:
        schema = schemas.get(schema_name)
        if schema is None:
            return [
                (
                    "SECURITY_DEFINER_SEARCH_PATH_SCHEMA_MISSING",
                    "critical",
                    f"The function search_path references non-system schema {schema_name!r}, which is absent from the inventory",
                )
            ]
        if (
            schema.get("can_create") is True
            or schema.get("owner_role") == current_role
            or schema.get("member_of_owner") is True
        ):
            return [
                (
                    "SECURITY_DEFINER_WRITABLE_SEARCH_PATH",
                    "critical",
                    f"The runtime role can create objects in or assume ownership of search_path schema {schema_name!r}",
                )
            ]
        review_schemas.append(schema_name)

    if review_schemas:
        return [
            (
                "SECURITY_DEFINER_CUSTOM_SCHEMA_REVIEW",
                "warning",
                "Review the function body and all CREATE grants on trusted search_path schemas: "
                + ", ".join(review_schemas),
            )
        ]
    return [
        (
            "SECURITY_DEFINER_EXECUTABLE",
            "warning",
            "A SECURITY DEFINER routine is executable by the runtime role; review its body and owner even though its search_path is pinned to pg_catalog, pg_temp",
        )
    ]


def build_runtime_preflight_report(inventory: dict[str, Any]) -> dict[str, Any]:
    """Evaluate collected catalog evidence without changing the database."""
    findings: list[dict[str, str]] = []

    def add(
        code: str,
        detail: str,
        *,
        severity: str = "critical",
        object_name: str = "",
    ) -> None:
        finding = {"severity": severity, "code": code, "detail": detail}
        if object_name:
            finding["object"] = object_name
        findings.append(finding)

    role = inventory.get("role") or {}
    expected_role = inventory.get("expected_role", "")
    current_role = role.get("current_role")
    if current_role != expected_role:
        add(
            "RUNTIME_ROLE_MISMATCH",
            "current_user does not match the configured POSTGRES_USER",
            object_name=str(current_role or "<unresolved>"),
        )
    if role.get("session_role") != current_role:
        add(
            "ROLE_SWITCHING",
            "session_user differs from current_user; runtime role switching is not allowed",
        )
    if role.get("rolcanlogin") is not True:
        add("RUNTIME_ROLE_NOT_LOGIN", "The runtime identity is not a LOGIN role")
    for attribute, code, detail in (
        ("rolsuper", "RUNTIME_SUPERUSER", "The runtime role is a superuser"),
        ("rolbypassrls", "RUNTIME_BYPASS_RLS", "The runtime role has BYPASSRLS"),
        ("rolcreaterole", "RUNTIME_CREATE_ROLE", "The runtime role can create or alter roles"),
        ("rolcreatedb", "RUNTIME_CREATE_DATABASE", "The runtime role can create databases"),
        ("rolreplication", "RUNTIME_REPLICATION", "The runtime role has replication privileges"),
    ):
        if role.get(attribute) is True:
            add(code, detail)
    if role.get("can_connect") is not True:
        add("DATABASE_CONNECT_MISSING", "The runtime role lacks CONNECT on the current database")

    for membership in inventory.get("memberships", []):
        if any(
            membership.get(attribute) is True
            for attribute in (
                "rolsuper",
                "rolbypassrls",
                "rolcreaterole",
                "rolcreatedb",
                "rolreplication",
            )
        ):
            add(
                "PRIVILEGED_ROLE_MEMBERSHIP",
                "The runtime role is a member of a role with elevated database attributes",
                object_name=membership["role_name"],
            )

    database = inventory.get("database") or {}
    if not database:
        add("DATABASE_INVENTORY_MISSING", "The current database owner and ACLs could not be inventoried")
    if (
        database.get("owner_role") == current_role
        or database.get("member_of_owner") is True
    ):
        add(
            "DATABASE_OWNER_ACCESS",
            "The runtime role owns or can assume the current database owner role",
            object_name=str(database.get("database_name", "")),
        )
    if database.get("can_create") is True:
        add(
            "DATABASE_CREATE_PRIVILEGE",
            "The runtime role can create schemas in the current database",
            object_name=str(database.get("database_name", "")),
        )

    schemas = inventory.get("schemas", [])
    public_schema = next(
        (schema for schema in schemas if schema.get("schema_name") == "public"),
        None,
    )
    if public_schema is None:
        add("PUBLIC_SCHEMA_MISSING", "The required public schema is missing")
    elif public_schema.get("can_use") is not True:
        add("PUBLIC_SCHEMA_USAGE_MISSING", "The runtime role lacks USAGE on public")

    for schema in schemas:
        name = schema["schema_name"]
        if schema.get("owner_role") == current_role or schema.get("member_of_owner") is True:
            add(
                "SCHEMA_OWNER_ACCESS",
                "The runtime role owns or can assume the schema owner role",
                object_name=name,
            )
        if schema.get("can_create") is True:
            add(
                "SCHEMA_CREATE_PRIVILEGE",
                "The runtime role can create persistent objects in this schema",
                object_name=name,
            )

    for relation in inventory.get("relations", []):
        name = f'{relation["schema_name"]}.{relation["object_name"]}'
        if relation.get("owner_role") == current_role or relation.get("member_of_owner") is True:
            add(
                "RELATION_OWNER_ACCESS",
                "The runtime role owns or can assume the relation owner role",
                object_name=name,
            )
        if relation.get("can_truncate") is True:
            add(
                "RELATION_TRUNCATE_PRIVILEGE",
                "The runtime role can TRUNCATE this application relation",
                object_name=name,
            )
        if relation.get("can_create_trigger") is True:
            add(
                "RELATION_TRIGGER_PRIVILEGE",
                "The runtime role can create triggers on this application relation",
                object_name=name,
            )

    for sequence in inventory.get("sequences", []):
        name = f'{sequence["schema_name"]}.{sequence["sequence_name"]}'
        if sequence.get("owner_role") == current_role:
            add(
                "SEQUENCE_OWNER_ACCESS",
                "The runtime role owns this sequence",
                object_name=name,
            )
        if sequence.get("can_update") is True:
            add(
                "SEQUENCE_UPDATE_PRIVILEGE",
                "The runtime role can change sequence values with setval",
                object_name=name,
            )
        if sequence.get("can_use") is not True or sequence.get("can_select") is not True:
            add(
                "SEQUENCE_USAGE_MISSING",
                "The runtime role requires USAGE and SELECT on this sequence",
                object_name=name,
            )

    schemas_by_name = {
        schema["schema_name"]: schema
        for schema in inventory.get("schemas", [])
    }
    trigger_contexts: dict[int, list[str]] = {}
    for trigger in inventory.get("trigger_routines", []):
        trigger_contexts.setdefault(trigger["routine_oid"], []).append(
            f'{trigger["table_schema"]}.{trigger["table_name"]}.{trigger["trigger_name"]}'
        )
    event_trigger_contexts: dict[int, list[str]] = {}
    for event_trigger in inventory.get("event_trigger_routines", []):
        event_trigger_contexts.setdefault(event_trigger["routine_oid"], []).append(
            event_trigger["event_trigger_name"]
        )

    for routine in inventory.get("routines", []):
        name = f'{routine["schema_name"]}.{routine["routine_name"]}'
        if routine.get("owner_role") == current_role or routine.get("member_of_owner") is True:
            add(
                "ROUTINE_OWNER_ACCESS",
                "The runtime role owns or can assume the routine owner role",
                object_name=name,
            )
        return_type = routine.get("return_type")
        if (
            return_type in {"trigger", "event_trigger"}
            and routine.get("executable_by_runtime") is True
        ):
            add(
                "TRIGGER_ENTRYPOINT_EXECUTE",
                "The runtime role can directly execute a trigger-only routine; trigger entry points must remain unavailable to the API role",
                object_name=name,
            )
        directly_executable = (
            routine.get("executable_by_runtime") is True
            and return_type not in {"trigger", "event_trigger"}
        )
        routine_oid = routine.get("routine_oid")
        trigger_sources = trigger_contexts.get(routine_oid, [])
        event_trigger_sources = event_trigger_contexts.get(routine_oid, [])
        if routine.get("security_definer") is True and (
            directly_executable or trigger_sources or event_trigger_sources
        ):
            path_findings = _security_definer_search_path_findings(
                routine,
                schemas=schemas_by_name,
                current_role=current_role,
            )
            invocation_contexts = []
            if directly_executable:
                invocation_contexts.append("directly executable by the runtime role")
            if trigger_sources:
                invocation_contexts.append(
                    "invoked by DML triggers on " + ", ".join(trigger_sources)
                )
            if event_trigger_sources:
                invocation_contexts.append(
                    "invoked by enabled event triggers " + ", ".join(event_trigger_sources)
                )
            for code, severity, detail in path_findings:
                if trigger_sources or event_trigger_sources:
                    detail = detail + "; reachability: " + "; ".join(invocation_contexts)
                add(code, detail, severity=severity, object_name=name)

    for item in inventory.get("types", []):
        if item.get("owner_role") == current_role or item.get("member_of_owner") is True:
            add(
                "TYPE_OWNER_ACCESS",
                "The runtime role owns or can assume the type owner role",
                object_name=f'{item["schema_name"]}.{item["type_name"]}',
            )

    for extension in inventory.get("extensions", []):
        if extension.get("owner_role") == current_role or extension.get("member_of_owner") is True:
            add(
                "EXTENSION_OWNER_ACCESS",
                "The runtime role owns or can assume the extension owner role",
                object_name=extension["extension_name"],
            )

    for grant in inventory.get("default_privileges", []):
        if grant.get("member_of_owner") is True:
            add(
                "DEFAULT_ACL_OWNER_MEMBERSHIP",
                "The runtime role can assume the owner role that defines future object privileges",
                object_name=f'{grant["schema_name"]} (owner: {grant["owner_role"]})',
            )
        add(
            "DANGEROUS_DEFAULT_PRIVILEGE",
            (
                f'{grant["grantee"]} receives {grant["privilege_type"]} on future '
                f'{"tables" if grant["object_type"] == "r" else "sequences"}'
            ),
            object_name=f'{grant["schema_name"]} (owner: {grant["owner_role"]})',
        )

    for grant in inventory.get("default_function_privileges", []):
        object_name = f'{grant["schema_name"]} (creator: {grant["owner_role"]})'
        if grant.get("member_of_owner") is True:
            add(
                "DEFAULT_FUNCTION_OWNER_ACCESS",
                "The runtime role can assume the role that creates future routines in this schema",
                object_name=object_name,
            )
        grantee = grant.get("grantee", "unknown role")
        add(
            "DEFAULT_FUNCTION_EXECUTE",
            (
                f'Future functions/procedures created by {grant["owner_role"]} '
                f'in schema {grant["schema_name"]} grant EXECUTE to {grantee}'
            ),
            severity="warning",
            object_name=object_name,
        )

    protected = {row["table_name"]: row for row in inventory.get("protected_tables", [])}
    missing = set(PROTECTED_TABLES) - set(protected)
    for table_name in sorted(missing):
        add(
            "CLOSE_RUN_TABLE_MISSING",
            "A required immutable close-run evidence table is missing",
            object_name=table_name,
        )
    for table_name, row in protected.items():
        if row.get("can_select") is not True or row.get("can_insert") is not True:
            add(
                "CLOSE_RUN_REQUIRED_PRIVILEGE_MISSING",
                "The runtime role requires SELECT and INSERT on the close-run evidence table",
                object_name=table_name,
            )
        if any(
            row.get(attribute) is True
            for attribute in (
                "can_update",
                "can_update_any_column",
                "can_delete",
                "can_truncate",
                "can_create_trigger",
            )
        ):
            add(
                "CLOSE_RUN_MUTATION_PRIVILEGE",
                "The runtime role has a forbidden mutation or trigger privilege on close-run evidence",
                object_name=table_name,
            )

    treasury_guard_rows = {
        (row["table_name"], row["trigger_name"]): row
        for row in inventory.get("treasury_source_guard_triggers", [])
    }
    reported_function_body_mismatches: set[str] = set()
    for (
        table_name,
        trigger_name,
        required_type,
        expected_function_name,
    ) in TREASURY_SOURCE_GUARD_TRIGGERS:
        object_name = f"public.{table_name}.{trigger_name}"
        trigger = treasury_guard_rows.get((table_name, trigger_name))
        if trigger is None:
            add(
                "TREASURY_SOURCE_GUARD_MISSING",
                "A required Treasury source integrity trigger is missing",
                object_name=object_name,
            )
            continue

        if trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "TREASURY_SOURCE_GUARD_NOT_ENABLED",
                "A required Treasury source trigger is disabled or only enabled for replica sessions",
                object_name=object_name,
            )

        try:
            actual_type = int(trigger.get("trigger_type"))
        except (TypeError, ValueError):
            actual_type = 0
        if actual_type != required_type:
            add(
                "TREASURY_SOURCE_GUARD_DEFINITION_MISMATCH",
                (
                    "A required Treasury source trigger no longer matches its expected "
                    "BEFORE row mutation or statement TRUNCATE definition"
                ),
                object_name=object_name,
            )

        try:
            update_column_count = int(trigger.get("update_column_count"))
            trigger_argument_count = int(trigger.get("trigger_argument_count"))
            trigger_argument_bytes = int(trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            update_column_count = -1
            trigger_argument_count = -1
            trigger_argument_bytes = -1

        if (
            update_column_count != 0
            or trigger.get("has_when_condition") is not False
            or trigger_argument_count != 0
            or trigger_argument_bytes != 0
        ):
            add(
                "TREASURY_SOURCE_GUARD_TRIGGER_FILTER_MISMATCH",
                (
                    "A required Treasury source trigger must have no UPDATE column filter, "
                    "no WHEN predicate and no trigger arguments"
                ),
                object_name=object_name,
            )

        function_target_matches = (
            trigger.get("function_schema") == "public"
            and trigger.get("function_name") == expected_function_name
            and trigger.get("return_type") == "trigger"
            and trigger.get("security_definer") is False
        )
        if not function_target_matches:
            add(
                "TREASURY_SOURCE_GUARD_FUNCTION_MISMATCH",
                (
                    "A required Treasury source trigger no longer invokes its expected "
                    "public SECURITY INVOKER trigger function"
                ),
                object_name=object_name,
            )
            continue

        expected_function = IMMUTABILITY_GUARD_FUNCTIONS.get(expected_function_name)
        try:
            actual_argument_count = int(trigger.get("function_argument_count"))
        except (TypeError, ValueError):
            actual_argument_count = -1
        body_matches = (
            expected_function is not None
            and trigger.get("function_language") == expected_function["language"]
            and actual_argument_count == expected_function["argument_count"]
            and _normalize_trigger_function_source(trigger.get("function_source"))
            == expected_function["source"]
        )
        if not body_matches and expected_function_name not in reported_function_body_mismatches:
            add(
                "TREASURY_SOURCE_GUARD_FUNCTION_BODY_MISMATCH",
                (
                    "A required Treasury trigger function no longer matches its reviewed "
                    "language, zero-argument signature and PL/pgSQL body"
                ),
                object_name=f"public.{expected_function_name}",
            )
            reported_function_body_mismatches.add(expected_function_name)


    audit_row_guard_rows = {
        (row["table_name"], row["trigger_name"]): row
        for row in inventory.get("audit_logs_row_guard_triggers", [])
    }
    for (
        table_name,
        trigger_name,
        required_type,
        expected_function_name,
    ) in AUDIT_LOGS_ROW_GUARD_TRIGGERS:
        object_name = f"public.{table_name}.{trigger_name}"
        trigger = audit_row_guard_rows.get((table_name, trigger_name))
        if trigger is None:
            add(
                "AUDIT_LOGS_ROW_GUARD_MISSING",
                "A required audit-log UPDATE/DELETE immutability trigger is missing",
                object_name=object_name,
            )
            continue

        if trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "AUDIT_LOGS_ROW_GUARD_NOT_ENABLED",
                "A required audit-log row trigger is disabled or only enabled for replica sessions",
                object_name=object_name,
            )

        try:
            actual_type = int(trigger.get("trigger_type"))
        except (TypeError, ValueError):
            actual_type = 0
        if actual_type != required_type:
            add(
                "AUDIT_LOGS_ROW_GUARD_DEFINITION_MISMATCH",
                "An audit-log row trigger no longer matches its exact BEFORE UPDATE/DELETE definition",
                object_name=object_name,
            )

        try:
            update_column_count = int(trigger.get("update_column_count"))
            trigger_argument_count = int(trigger.get("trigger_argument_count"))
            trigger_argument_bytes = int(trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            update_column_count = -1
            trigger_argument_count = -1
            trigger_argument_bytes = -1
        if (
            update_column_count != 0
            or trigger.get("has_when_condition") is not False
            or trigger_argument_count != 0
            or trigger_argument_bytes != 0
        ):
            add(
                "AUDIT_LOGS_ROW_GUARD_FILTER_MISMATCH",
                "Audit-log row triggers must have no UPDATE-column filter, WHEN predicate or trigger arguments",
                object_name=object_name,
            )

        function_target_matches = (
            trigger.get("function_schema") == "public"
            and trigger.get("function_name") == expected_function_name
            and trigger.get("return_type") == "trigger"
            and trigger.get("security_definer") is False
        )
        if not function_target_matches:
            add(
                "AUDIT_LOGS_ROW_GUARD_FUNCTION_MISMATCH",
                "An audit-log row trigger no longer invokes its expected public SECURITY INVOKER function",
                object_name=object_name,
            )
            continue

        expected_function = IMMUTABILITY_GUARD_FUNCTIONS.get(expected_function_name)
        try:
            actual_argument_count = int(trigger.get("function_argument_count"))
        except (TypeError, ValueError):
            actual_argument_count = -1
        body_matches = (
            expected_function is not None
            and trigger.get("function_language") == expected_function["language"]
            and actual_argument_count == expected_function["argument_count"]
            and _normalize_trigger_function_source(trigger.get("function_source"))
            == expected_function["source"]
        )
        if not body_matches and expected_function_name not in reported_function_body_mismatches:
            add(
                "AUDIT_LOGS_ROW_GUARD_FUNCTION_BODY_MISMATCH",
                "The audit-log immutability function no longer matches its reviewed PL/pgSQL body",
                object_name=f"public.{expected_function_name}",
            )
            reported_function_body_mismatches.add(expected_function_name)

    ledger_row_guard_rows = {
        (row["table_name"], row["trigger_name"]): row
        for row in inventory.get("ledger_postings_row_guard_triggers", [])
    }
    for (
        table_name,
        trigger_name,
        required_type,
        expected_function_name,
    ) in LEDGER_POSTINGS_ROW_GUARD_TRIGGERS:
        object_name = f"public.{table_name}.{trigger_name}"
        trigger = ledger_row_guard_rows.get((table_name, trigger_name))
        if trigger is None:
            add(
                "LEDGER_POSTINGS_ROW_GUARD_MISSING",
                "A required ledger-postings UPDATE/DELETE immutability trigger is missing",
                object_name=object_name,
            )
            continue

        if trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "LEDGER_POSTINGS_ROW_GUARD_NOT_ENABLED",
                "A required ledger-postings row trigger is disabled or only enabled for replica sessions",
                object_name=object_name,
            )

        try:
            actual_type = int(trigger.get("trigger_type"))
        except (TypeError, ValueError):
            actual_type = 0
        if actual_type != required_type:
            add(
                "LEDGER_POSTINGS_ROW_GUARD_DEFINITION_MISMATCH",
                "A ledger-postings row trigger no longer matches its exact BEFORE UPDATE/DELETE definition",
                object_name=object_name,
            )

        try:
            update_column_count = int(trigger.get("update_column_count"))
            trigger_argument_count = int(trigger.get("trigger_argument_count"))
            trigger_argument_bytes = int(trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            update_column_count = -1
            trigger_argument_count = -1
            trigger_argument_bytes = -1
        if (
            update_column_count != 0
            or trigger.get("has_when_condition") is not False
            or trigger_argument_count != 0
            or trigger_argument_bytes != 0
        ):
            add(
                "LEDGER_POSTINGS_ROW_GUARD_FILTER_MISMATCH",
                "Ledger-postings row guards must have no UPDATE-column filter, WHEN predicate or trigger arguments",
                object_name=object_name,
            )

        function_target_matches = (
            trigger.get("function_schema") == "public"
            and trigger.get("function_name") == expected_function_name
            and trigger.get("return_type") == "trigger"
            and trigger.get("security_definer") is False
        )
        if not function_target_matches:
            add(
                "LEDGER_POSTINGS_ROW_GUARD_FUNCTION_MISMATCH",
                "A ledger-postings row trigger no longer invokes its expected public SECURITY INVOKER function",
                object_name=object_name,
            )
            continue

        expected_function = IMMUTABILITY_GUARD_FUNCTIONS.get(expected_function_name)
        try:
            actual_argument_count = int(trigger.get("function_argument_count"))
        except (TypeError, ValueError):
            actual_argument_count = -1
        body_matches = (
            expected_function is not None
            and trigger.get("function_language") == expected_function["language"]
            and actual_argument_count == expected_function["argument_count"]
            and _normalize_trigger_function_source(trigger.get("function_source"))
            == expected_function["source"]
        )
        if (
            not body_matches
            and expected_function_name not in reported_function_body_mismatches
        ):
            add(
                "LEDGER_POSTINGS_ROW_GUARD_FUNCTION_BODY_MISMATCH",
                "The ledger-postings UPDATE/DELETE guard function no longer matches its reviewed PL/pgSQL body",
                object_name=f"public.{expected_function_name}",
            )
            reported_function_body_mismatches.add(expected_function_name)

    ledger_table, ledger_trigger_name, ledger_required_type, ledger_function_name = (
        LEDGER_POSTINGS_TRUNCATE_GUARD
    )
    ledger_trigger = next(
        (
            row
            for row in inventory.get("ledger_postings_truncate_guard", [])
            if row.get("table_name") == ledger_table
            and row.get("trigger_name") == ledger_trigger_name
        ),
        None,
    )
    ledger_object = f"public.{ledger_table}.{ledger_trigger_name}"
    if ledger_trigger is None:
        add(
            "LEDGER_POSTINGS_TRUNCATE_GUARD_MISSING",
            "The required ledger-postings TRUNCATE guard is missing",
            object_name=ledger_object,
        )
    else:
        if ledger_trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "LEDGER_POSTINGS_TRUNCATE_GUARD_NOT_ENABLED",
                "The ledger-postings TRUNCATE guard is disabled or only enabled for replica sessions",
                object_name=ledger_object,
            )

        try:
            ledger_actual_type = int(ledger_trigger.get("trigger_type"))
        except (TypeError, ValueError):
            ledger_actual_type = 0
        if ledger_actual_type != ledger_required_type:
            add(
                "LEDGER_POSTINGS_TRUNCATE_GUARD_DEFINITION_MISMATCH",
                "The ledger-postings guard no longer matches its BEFORE STATEMENT TRUNCATE definition",
                object_name=ledger_object,
            )

        try:
            ledger_update_columns = int(ledger_trigger.get("update_column_count"))
            ledger_argument_count = int(ledger_trigger.get("trigger_argument_count"))
            ledger_argument_bytes = int(ledger_trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            ledger_update_columns = -1
            ledger_argument_count = -1
            ledger_argument_bytes = -1
        if (
            ledger_update_columns != 0
            or ledger_trigger.get("has_when_condition") is not False
            or ledger_argument_count != 0
            or ledger_argument_bytes != 0
        ):
            add(
                "LEDGER_POSTINGS_TRUNCATE_GUARD_FILTER_MISMATCH",
                "The ledger-postings TRUNCATE guard must have no filters, WHEN predicate or trigger arguments",
                object_name=ledger_object,
            )

        ledger_function_matches = (
            ledger_trigger.get("function_schema") == "public"
            and ledger_trigger.get("function_name") == ledger_function_name
            and ledger_trigger.get("return_type") == "trigger"
            and ledger_trigger.get("security_definer") is False
        )
        if not ledger_function_matches:
            add(
                "LEDGER_POSTINGS_TRUNCATE_GUARD_FUNCTION_MISMATCH",
                "The ledger-postings TRUNCATE guard no longer invokes its expected public SECURITY INVOKER function",
                object_name=ledger_object,
            )
        else:
            expected_ledger_function = IMMUTABILITY_GUARD_FUNCTIONS.get(
                ledger_function_name
            )
            try:
                ledger_function_arguments = int(
                    ledger_trigger.get("function_argument_count")
                )
            except (TypeError, ValueError):
                ledger_function_arguments = -1
            ledger_body_matches = (
                expected_ledger_function is not None
                and ledger_trigger.get("function_language")
                == expected_ledger_function["language"]
                and ledger_function_arguments
                == expected_ledger_function["argument_count"]
                and _normalize_trigger_function_source(
                    ledger_trigger.get("function_source")
                )
                == expected_ledger_function["source"]
            )
            if not ledger_body_matches:
                add(
                    "LEDGER_POSTINGS_TRUNCATE_GUARD_FUNCTION_BODY_MISMATCH",
                    "The ledger-postings TRUNCATE guard function no longer matches its reviewed PL/pgSQL body",
                    object_name=f"public.{ledger_function_name}",
                )

    audit_table, audit_trigger_name, audit_required_type, audit_function_name = (
        AUDIT_LOGS_TRUNCATE_GUARD
    )
    audit_trigger = next(
        (
            row
            for row in inventory.get("audit_logs_truncate_guard", [])
            if row.get("table_name") == audit_table
            and row.get("trigger_name") == audit_trigger_name
        ),
        None,
    )
    audit_object = f"public.{audit_table}.{audit_trigger_name}"
    if audit_trigger is None:
        add(
            "AUDIT_LOGS_TRUNCATE_GUARD_MISSING",
            "The required audit-log TRUNCATE guard is missing",
            object_name=audit_object,
        )
    else:
        if audit_trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "AUDIT_LOGS_TRUNCATE_GUARD_NOT_ENABLED",
                "The audit-log TRUNCATE guard is disabled or only enabled for replica sessions",
                object_name=audit_object,
            )

        try:
            audit_actual_type = int(audit_trigger.get("trigger_type"))
        except (TypeError, ValueError):
            audit_actual_type = 0
        if audit_actual_type != audit_required_type:
            add(
                "AUDIT_LOGS_TRUNCATE_GUARD_DEFINITION_MISMATCH",
                "The audit-log guard no longer matches its BEFORE STATEMENT TRUNCATE definition",
                object_name=audit_object,
            )

        try:
            audit_update_columns = int(audit_trigger.get("update_column_count"))
            audit_argument_count = int(audit_trigger.get("trigger_argument_count"))
            audit_argument_bytes = int(audit_trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            audit_update_columns = -1
            audit_argument_count = -1
            audit_argument_bytes = -1
        if (
            audit_update_columns != 0
            or audit_trigger.get("has_when_condition") is not False
            or audit_argument_count != 0
            or audit_argument_bytes != 0
        ):
            add(
                "AUDIT_LOGS_TRUNCATE_GUARD_FILTER_MISMATCH",
                "The audit-log TRUNCATE guard must have no filters, WHEN predicate or trigger arguments",
                object_name=audit_object,
            )

        audit_function_matches = (
            audit_trigger.get("function_schema") == "public"
            and audit_trigger.get("function_name") == audit_function_name
            and audit_trigger.get("return_type") == "trigger"
            and audit_trigger.get("security_definer") is False
        )
        if not audit_function_matches:
            add(
                "AUDIT_LOGS_TRUNCATE_GUARD_FUNCTION_MISMATCH",
                "The audit-log TRUNCATE guard no longer invokes its expected public SECURITY INVOKER function",
                object_name=audit_object,
            )
        else:
            expected_audit_function = IMMUTABILITY_GUARD_FUNCTIONS.get(
                audit_function_name
            )
            try:
                audit_function_arguments = int(
                    audit_trigger.get("function_argument_count")
                )
            except (TypeError, ValueError):
                audit_function_arguments = -1
            audit_body_matches = (
                expected_audit_function is not None
                and audit_trigger.get("function_language")
                == expected_audit_function["language"]
                and audit_function_arguments
                == expected_audit_function["argument_count"]
                and _normalize_trigger_function_source(
                    audit_trigger.get("function_source")
                )
                == expected_audit_function["source"]
            )
            if (
                not audit_body_matches
                and audit_function_name not in reported_function_body_mismatches
            ):
                add(
                    "AUDIT_LOGS_TRUNCATE_GUARD_FUNCTION_BODY_MISMATCH",
                    "The audit-log TRUNCATE guard function no longer matches its reviewed PL/pgSQL body",
                    object_name=f"public.{audit_function_name}",
                )

    close_run_guard_rows = {
        (row["table_name"], row["trigger_name"]): row
        for row in inventory.get("close_run_immutability_guard_triggers", [])
    }
    reported_close_run_function_body_mismatch = False
    for (
        table_name,
        trigger_name,
        required_type,
        expected_function_name,
    ) in CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS:
        object_name = f"public.{table_name}.{trigger_name}"
        trigger = close_run_guard_rows.get((table_name, trigger_name))
        if trigger is None:
            add(
                "CLOSE_RUN_IMMUTABILITY_GUARD_MISSING",
                "A required period-close evidence UPDATE/DELETE/TRUNCATE guard is missing",
                object_name=object_name,
            )
            continue

        if trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "CLOSE_RUN_IMMUTABILITY_GUARD_NOT_ENABLED",
                "A required period-close evidence immutability trigger is disabled or only enabled for replica sessions",
                object_name=object_name,
            )

        try:
            actual_type = int(trigger.get("trigger_type"))
        except (TypeError, ValueError):
            actual_type = 0
        if actual_type != required_type:
            add(
                "CLOSE_RUN_IMMUTABILITY_GUARD_DEFINITION_MISMATCH",
                "A period-close evidence trigger no longer matches its exact BEFORE row UPDATE/DELETE or statement TRUNCATE definition",
                object_name=object_name,
            )

        try:
            update_column_count = int(trigger.get("update_column_count"))
            trigger_argument_count = int(trigger.get("trigger_argument_count"))
            trigger_argument_bytes = int(trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            update_column_count = -1
            trigger_argument_count = -1
            trigger_argument_bytes = -1
        if (
            update_column_count != 0
            or trigger.get("has_when_condition") is not False
            or trigger_argument_count != 0
            or trigger_argument_bytes != 0
        ):
            add(
                "CLOSE_RUN_IMMUTABILITY_GUARD_FILTER_MISMATCH",
                "Period-close evidence immutability guards must have no UPDATE-column filter, WHEN predicate or trigger arguments",
                object_name=object_name,
            )

        function_target_matches = (
            trigger.get("function_schema") == "public"
            and trigger.get("function_name") == expected_function_name
            and trigger.get("return_type") == "trigger"
            and trigger.get("security_definer") is False
        )
        if not function_target_matches:
            add(
                "CLOSE_RUN_IMMUTABILITY_GUARD_FUNCTION_MISMATCH",
                "A period-close evidence trigger no longer invokes its expected public SECURITY INVOKER function",
                object_name=object_name,
            )
            continue

        expected_function = IMMUTABILITY_GUARD_FUNCTIONS.get(expected_function_name)
        try:
            actual_argument_count = int(trigger.get("function_argument_count"))
        except (TypeError, ValueError):
            actual_argument_count = -1
        body_matches = (
            expected_function is not None
            and trigger.get("function_language") == expected_function["language"]
            and actual_argument_count == expected_function["argument_count"]
            and _normalize_trigger_function_source(trigger.get("function_source"))
            == expected_function["source"]
        )
        if not body_matches and not reported_close_run_function_body_mismatch:
            add(
                "CLOSE_RUN_IMMUTABILITY_GUARD_FUNCTION_BODY_MISMATCH",
                "The period-close evidence immutability function no longer matches its reviewed PL/pgSQL body",
                object_name=f"public.{expected_function_name}",
            )
            reported_close_run_function_body_mismatch = True

    journal_reversal_guard_rows = {
        (row["table_name"], row["trigger_name"]): row
        for row in inventory.get("journal_reversal_event_guard_triggers", [])
    }
    reported_journal_reversal_function_body_mismatches: set[str] = set()
    for (
        table_name,
        trigger_name,
        required_type,
        expected_function_name,
    ) in JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS:
        object_name = f"public.{table_name}.{trigger_name}"
        trigger = journal_reversal_guard_rows.get((table_name, trigger_name))
        if trigger is None:
            add(
                "JOURNAL_REVERSAL_EVENT_GUARD_MISSING",
                "A required journal-reversal lifecycle or append-only guard is missing",
                object_name=object_name,
            )
            continue

        if trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "JOURNAL_REVERSAL_EVENT_GUARD_NOT_ENABLED",
                "A required journal-reversal event guard is disabled or only enabled for replica sessions",
                object_name=object_name,
            )

        try:
            actual_type = int(trigger.get("trigger_type"))
        except (TypeError, ValueError):
            actual_type = 0
        if actual_type != required_type:
            add(
                "JOURNAL_REVERSAL_EVENT_GUARD_DEFINITION_MISMATCH",
                "A journal-reversal event guard no longer matches its exact BEFORE ROW INSERT/UPDATE/DELETE or statement TRUNCATE definition",
                object_name=object_name,
            )

        try:
            update_column_count = int(trigger.get("update_column_count"))
            trigger_argument_count = int(trigger.get("trigger_argument_count"))
            trigger_argument_bytes = int(trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            update_column_count = -1
            trigger_argument_count = -1
            trigger_argument_bytes = -1
        if (
            update_column_count != 0
            or trigger.get("has_when_condition") is not False
            or trigger_argument_count != 0
            or trigger_argument_bytes != 0
        ):
            add(
                "JOURNAL_REVERSAL_EVENT_GUARD_FILTER_MISMATCH",
                "Journal-reversal event guards must have no column filter, WHEN predicate or trigger arguments",
                object_name=object_name,
            )

        function_target_matches = (
            trigger.get("function_schema") == "public"
            and trigger.get("function_name") == expected_function_name
            and trigger.get("return_type") == "trigger"
            and trigger.get("security_definer") is False
        )
        if not function_target_matches:
            add(
                "JOURNAL_REVERSAL_EVENT_GUARD_FUNCTION_MISMATCH",
                "A journal-reversal event guard no longer invokes its expected public SECURITY INVOKER function",
                object_name=object_name,
            )
            continue

        expected_function = IMMUTABILITY_GUARD_FUNCTIONS.get(expected_function_name)
        try:
            actual_argument_count = int(trigger.get("function_argument_count"))
        except (TypeError, ValueError):
            actual_argument_count = -1
        body_matches = (
            expected_function is not None
            and trigger.get("function_language") == expected_function["language"]
            and actual_argument_count == expected_function["argument_count"]
            and _normalize_trigger_function_source(trigger.get("function_source"))
            == expected_function["source"]
        )
        if (
            not body_matches
            and expected_function_name not in reported_journal_reversal_function_body_mismatches
        ):
            add(
                "JOURNAL_REVERSAL_EVENT_GUARD_FUNCTION_BODY_MISMATCH",
                "A journal-reversal event guard function no longer matches its reviewed PL/pgSQL body",
                object_name=f"public.{expected_function_name}",
            )
            reported_journal_reversal_function_body_mismatches.add(expected_function_name)

    supplier_reconciliation_guard_rows = {
        (row["table_name"], row["trigger_name"]): row
        for row in inventory.get(
            "supplier_payment_reconciliation_event_immutability_guard_triggers", []
        )
    }
    reported_supplier_reconciliation_function_body_mismatches: set[str] = set()
    for (
        table_name,
        trigger_name,
        required_type,
        expected_function_name,
    ) in SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_TRIGGERS:
        object_name = f"public.{table_name}.{trigger_name}"
        trigger = supplier_reconciliation_guard_rows.get((table_name, trigger_name))
        if trigger is None:
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_MISSING",
                "A required supplier-payment reconciliation event UPDATE/DELETE/TRUNCATE guard is missing",
                object_name=object_name,
            )
            continue

        if trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_NOT_ENABLED",
                "A supplier-payment reconciliation event immutability trigger is disabled or only enabled for replica sessions",
                object_name=object_name,
            )

        try:
            actual_type = int(trigger.get("trigger_type"))
        except (TypeError, ValueError):
            actual_type = 0
        if actual_type != required_type:
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_DEFINITION_MISMATCH",
                "A supplier-payment reconciliation event guard no longer matches its exact BEFORE row UPDATE/DELETE or statement TRUNCATE definition",
                object_name=object_name,
            )

        try:
            update_column_count = int(trigger.get("update_column_count"))
            trigger_argument_count = int(trigger.get("trigger_argument_count"))
            trigger_argument_bytes = int(trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            update_column_count = -1
            trigger_argument_count = -1
            trigger_argument_bytes = -1
        if (
            update_column_count != 0
            or trigger.get("has_when_condition") is not False
            or trigger_argument_count != 0
            or trigger_argument_bytes != 0
        ):
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_FILTER_MISMATCH",
                "Supplier-payment reconciliation event immutability guards must have no UPDATE-column filter, WHEN predicate or trigger arguments",
                object_name=object_name,
            )

        function_target_matches = (
            trigger.get("function_schema") == "public"
            and trigger.get("function_name") == expected_function_name
            and trigger.get("return_type") == "trigger"
            and trigger.get("security_definer") is False
        )
        if not function_target_matches:
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_FUNCTION_MISMATCH",
                "A supplier-payment reconciliation event guard no longer invokes its expected public SECURITY INVOKER function",
                object_name=object_name,
            )
            continue

        expected_function = IMMUTABILITY_GUARD_FUNCTIONS.get(expected_function_name)
        try:
            actual_argument_count = int(trigger.get("function_argument_count"))
        except (TypeError, ValueError):
            actual_argument_count = -1
        body_matches = (
            expected_function is not None
            and trigger.get("function_language") == expected_function["language"]
            and actual_argument_count == expected_function["argument_count"]
            and _normalize_trigger_function_source(trigger.get("function_source"))
            == expected_function["source"]
        )
        if (
            not body_matches
            and expected_function_name not in reported_supplier_reconciliation_function_body_mismatches
        ):
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_FUNCTION_BODY_MISMATCH",
                "The supplier-payment reconciliation event immutability function no longer matches its reviewed PL/pgSQL body",
                object_name=f"public.{expected_function_name}",
            )
            reported_supplier_reconciliation_function_body_mismatches.add(expected_function_name)


    supplier_reconciliation_ledger_link_guard_rows = {
        (row["table_name"], row["trigger_name"]): row
        for row in inventory.get(
            "supplier_payment_reconciliation_ledger_link_immutability_guard_triggers", []
        )
    }
    reported_supplier_reconciliation_ledger_link_function_body_mismatches: set[str] = set()
    for (
        table_name,
        trigger_name,
        required_type,
        expected_function_name,
    ) in SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_TRIGGERS:
        object_name = f"public.{table_name}.{trigger_name}"
        trigger = supplier_reconciliation_ledger_link_guard_rows.get((table_name, trigger_name))
        if trigger is None:
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_MISSING",
                "A required supplier-payment reconciliation ledger-link UPDATE/DELETE/TRUNCATE guard is missing",
                object_name=object_name,
            )
            continue

        if trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_NOT_ENABLED",
                "A supplier-payment reconciliation ledger-link immutability trigger is disabled or only enabled for replica sessions",
                object_name=object_name,
            )

        try:
            actual_type = int(trigger.get("trigger_type"))
        except (TypeError, ValueError):
            actual_type = 0
        if actual_type != required_type:
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_DEFINITION_MISMATCH",
                "A supplier-payment reconciliation ledger-link guard no longer matches its exact BEFORE row UPDATE/DELETE or statement TRUNCATE definition",
                object_name=object_name,
            )

        try:
            update_column_count = int(trigger.get("update_column_count"))
            trigger_argument_count = int(trigger.get("trigger_argument_count"))
            trigger_argument_bytes = int(trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            update_column_count = -1
            trigger_argument_count = -1
            trigger_argument_bytes = -1
        if (
            update_column_count != 0
            or trigger.get("has_when_condition") is not False
            or trigger_argument_count != 0
            or trigger_argument_bytes != 0
        ):
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_FILTER_MISMATCH",
                "Supplier-payment reconciliation ledger-link immutability guards must have no UPDATE-column filter, WHEN predicate or trigger arguments",
                object_name=object_name,
            )

        function_target_matches = (
            trigger.get("function_schema") == "public"
            and trigger.get("function_name") == expected_function_name
            and trigger.get("return_type") == "trigger"
            and trigger.get("security_definer") is False
        )
        if not function_target_matches:
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_FUNCTION_MISMATCH",
                "A supplier-payment reconciliation ledger-link guard no longer invokes its expected public SECURITY INVOKER function",
                object_name=object_name,
            )
            continue

        expected_function = IMMUTABILITY_GUARD_FUNCTIONS.get(expected_function_name)
        try:
            actual_argument_count = int(trigger.get("function_argument_count"))
        except (TypeError, ValueError):
            actual_argument_count = -1
        body_matches = (
            expected_function is not None
            and trigger.get("function_language") == expected_function["language"]
            and actual_argument_count == expected_function["argument_count"]
            and _normalize_trigger_function_source(trigger.get("function_source"))
            == expected_function["source"]
        )
        if (
            not body_matches
            and expected_function_name not in reported_supplier_reconciliation_ledger_link_function_body_mismatches
        ):
            add(
                "SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_FUNCTION_BODY_MISMATCH",
                "The supplier-payment reconciliation ledger-link immutability function no longer matches its reviewed PL/pgSQL body",
                object_name=f"public.{expected_function_name}",
            )
            reported_supplier_reconciliation_ledger_link_function_body_mismatches.add(expected_function_name)


    reconciliation_period_lock_guard_rows = {
        (row["table_name"], row["trigger_name"]): row
        for row in inventory.get("reconciliation_period_lock_guard_triggers", [])
    }
    reported_reconciliation_period_lock_function_body_mismatch = False
    for (
        table_name,
        trigger_name,
        required_type,
        expected_function_name,
    ) in RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS:
        object_name = f"public.{table_name}.{trigger_name}"
        trigger = reconciliation_period_lock_guard_rows.get((table_name, trigger_name))
        if trigger is None:
            add(
                "RECONCILIATION_PERIOD_LOCK_GUARD_MISSING",
                "A required reconciliation INSERT period-lock trigger is missing",
                object_name=object_name,
            )
            continue

        if trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "RECONCILIATION_PERIOD_LOCK_GUARD_NOT_ENABLED",
                "A reconciliation period-lock trigger is disabled or only enabled for replica sessions",
                object_name=object_name,
            )

        try:
            actual_type = int(trigger.get("trigger_type"))
        except (TypeError, ValueError):
            actual_type = 0
        if actual_type != required_type:
            add(
                "RECONCILIATION_PERIOD_LOCK_GUARD_DEFINITION_MISMATCH",
                "A reconciliation period-lock trigger no longer matches its exact BEFORE ROW INSERT definition",
                object_name=object_name,
            )

        try:
            update_column_count = int(trigger.get("update_column_count"))
            trigger_argument_count = int(trigger.get("trigger_argument_count"))
            trigger_argument_bytes = int(trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            update_column_count = -1
            trigger_argument_count = -1
            trigger_argument_bytes = -1
        if (
            update_column_count != 0
            or trigger.get("has_when_condition") is not False
            or trigger_argument_count != 0
            or trigger_argument_bytes != 0
        ):
            add(
                "RECONCILIATION_PERIOD_LOCK_GUARD_FILTER_MISMATCH",
                "Reconciliation period-lock triggers must have no column filter, WHEN predicate or trigger arguments",
                object_name=object_name,
            )

        function_target_matches = (
            trigger.get("function_schema") == "public"
            and trigger.get("function_name") == expected_function_name
            and trigger.get("return_type") == "trigger"
            and trigger.get("security_definer") is False
        )
        if not function_target_matches:
            add(
                "RECONCILIATION_PERIOD_LOCK_GUARD_FUNCTION_MISMATCH",
                "A reconciliation period-lock trigger no longer invokes its expected public SECURITY INVOKER function",
                object_name=object_name,
            )
            continue

        try:
            actual_argument_count = int(trigger.get("function_argument_count"))
        except (TypeError, ValueError):
            actual_argument_count = -1
        body_matches = (
            trigger.get("function_language") == "plpgsql"
            and actual_argument_count == 0
            and _normalize_trigger_function_source(trigger.get("function_source"))
            == RECONCILIATION_PERIOD_LOCK_FUNCTION_SOURCE
        )
        if not body_matches and not reported_reconciliation_period_lock_function_body_mismatch:
            add(
                "RECONCILIATION_PERIOD_LOCK_GUARD_FUNCTION_BODY_MISMATCH",
                "The reconciliation period-lock function no longer matches the reviewed migration 20261201_0053 body",
                object_name=f"public.{expected_function_name}",
            )
            reported_reconciliation_period_lock_function_body_mismatch = True


    reconciliation_cross_domain_guard_rows = {
        (row["table_name"], row["trigger_name"]): row
        for row in inventory.get("reconciliation_cross_domain_guard_triggers", [])
    }
    reported_reconciliation_cross_domain_function_body_mismatches: set[str] = set()
    for (
        table_name,
        trigger_name,
        required_type,
        expected_function_name,
        expected_when_condition,
    ) in RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS:
        object_name = f"public.{table_name}.{trigger_name}"
        trigger = reconciliation_cross_domain_guard_rows.get((table_name, trigger_name))
        if trigger is None:
            add(
                "RECONCILIATION_CROSS_DOMAIN_GUARD_MISSING",
                "A required cross-domain reconciliation or linked-entry reversal guard is missing",
                object_name=object_name,
            )
            continue

        if trigger.get("enabled_mode") not in {"O", "A"}:
            add(
                "RECONCILIATION_CROSS_DOMAIN_GUARD_NOT_ENABLED",
                "A cross-domain reconciliation guard is disabled or only enabled for replica sessions",
                object_name=object_name,
            )

        try:
            actual_type = int(trigger.get("trigger_type"))
        except (TypeError, ValueError):
            actual_type = 0
        if actual_type != required_type:
            add(
                "RECONCILIATION_CROSS_DOMAIN_GUARD_DEFINITION_MISMATCH",
                "A cross-domain reconciliation guard no longer matches its exact BEFORE ROW INSERT definition",
                object_name=object_name,
            )

        try:
            update_column_count = int(trigger.get("update_column_count"))
            trigger_argument_count = int(trigger.get("trigger_argument_count"))
            trigger_argument_bytes = int(trigger.get("trigger_argument_bytes"))
        except (TypeError, ValueError):
            update_column_count = -1
            trigger_argument_count = -1
            trigger_argument_bytes = -1
        actual_when_condition = _normalize_trigger_when_condition(
            trigger.get("when_condition")
        )
        expected_when_matches = (
            actual_when_condition == expected_when_condition
            and trigger.get("has_when_condition") is (expected_when_condition is not None)
        )
        if (
            update_column_count != 0
            or not expected_when_matches
            or trigger_argument_count != 0
            or trigger_argument_bytes != 0
        ):
            add(
                "RECONCILIATION_CROSS_DOMAIN_GUARD_FILTER_MISMATCH",
                "Cross-domain reconciliation guards must retain their reviewed WHEN predicate and have no column filter or trigger arguments",
                object_name=object_name,
            )

        function_target_matches = (
            trigger.get("function_schema") == "public"
            and trigger.get("function_name") == expected_function_name
            and trigger.get("return_type") == "trigger"
            and trigger.get("security_definer") is False
        )
        if not function_target_matches:
            add(
                "RECONCILIATION_CROSS_DOMAIN_GUARD_FUNCTION_MISMATCH",
                "A cross-domain reconciliation guard no longer invokes its expected public SECURITY INVOKER function",
                object_name=object_name,
            )
            continue

        expected_source = RECONCILIATION_CROSS_DOMAIN_FUNCTION_SOURCES.get(
            expected_function_name
        )
        try:
            actual_argument_count = int(trigger.get("function_argument_count"))
        except (TypeError, ValueError):
            actual_argument_count = -1
        body_matches = (
            expected_source is not None
            and trigger.get("function_language") == "plpgsql"
            and actual_argument_count == 0
            and _normalize_trigger_function_source(trigger.get("function_source"))
            == expected_source
        )
        if (
            not body_matches
            and expected_function_name
            not in reported_reconciliation_cross_domain_function_body_mismatches
        ):
            add(
                "RECONCILIATION_CROSS_DOMAIN_GUARD_FUNCTION_BODY_MISMATCH",
                "A cross-domain reconciliation guard function no longer matches its reviewed migration body",
                object_name=f"public.{expected_function_name}",
            )
            reported_reconciliation_cross_domain_function_body_mismatches.add(
                expected_function_name
            )

    critical_count = sum(item["severity"] == "critical" for item in findings)
    warning_count = sum(item["severity"] == "warning" for item in findings)
    status = "FAIL" if critical_count else "PASS_WITH_WARNINGS" if warning_count else "PASS"

    return {
        "status": status,
        "expected_role": expected_role,
        "database": {
            "name": role.get("database_name"),
            "server_version": role.get("server_version"),
            "current_schema": role.get("current_schema"),
            "current_role": current_role,
            "session_role": role.get("session_role"),
        },
        "summary": {
            "critical": critical_count,
            "warnings": warning_count,
            "schemas": len(schemas),
            "relations": len(inventory.get("relations", [])),
            "sequences": len(inventory.get("sequences", [])),
            "routines": len(inventory.get("routines", [])),
            "types": len(inventory.get("types", [])),
            "extensions": len(inventory.get("extensions", [])),
            "role_memberships": len(inventory.get("memberships", [])),
            "dangerous_default_privileges": len(inventory.get("default_privileges", [])),
            "default_function_execute_grants": len(inventory.get("default_function_privileges", [])),
            "runtime_reachable_triggers": len(inventory.get("trigger_routines", [])),
            "enabled_event_triggers": len(inventory.get("event_trigger_routines", [])),
            "treasury_source_guard_triggers": sum(
                1
                for table_name, trigger_name, _, _ in TREASURY_SOURCE_GUARD_TRIGGERS
                if (table_name, trigger_name) in treasury_guard_rows
            ),
            "ledger_postings_row_guard_triggers": sum(
                1
                for table_name, trigger_name, _, _ in LEDGER_POSTINGS_ROW_GUARD_TRIGGERS
                if (table_name, trigger_name) in ledger_row_guard_rows
            ),
            "ledger_postings_truncate_guard": 1 if ledger_trigger is not None else 0,
            "audit_logs_row_guard_triggers": sum(
                1
                for table_name, trigger_name, _, _ in AUDIT_LOGS_ROW_GUARD_TRIGGERS
                if (table_name, trigger_name) in audit_row_guard_rows
            ),
            "audit_logs_truncate_guard": 1 if audit_trigger is not None else 0,
            "close_run_immutability_guard_triggers": sum(
                1
                for table_name, trigger_name, _, _ in CLOSE_RUN_IMMUTABILITY_GUARD_TRIGGERS
                if (table_name, trigger_name) in close_run_guard_rows
            ),
            "journal_reversal_event_guard_triggers": sum(
                1
                for table_name, trigger_name, _, _ in JOURNAL_REVERSAL_EVENT_GUARD_TRIGGERS
                if (table_name, trigger_name) in journal_reversal_guard_rows
            ),
            "supplier_payment_reconciliation_event_immutability_guard_triggers": sum(
                1
                for table_name, trigger_name, _, _
                in SUPPLIER_PAYMENT_RECONCILIATION_EVENT_IMMUTABILITY_GUARD_TRIGGERS
                if (table_name, trigger_name) in supplier_reconciliation_guard_rows
            ),
            "supplier_payment_reconciliation_ledger_link_immutability_guard_triggers": sum(
                1
                for table_name, trigger_name, _, _
                in SUPPLIER_PAYMENT_RECONCILIATION_LEDGER_LINK_IMMUTABILITY_GUARD_TRIGGERS
                if (table_name, trigger_name) in supplier_reconciliation_ledger_link_guard_rows
            ),
            "reconciliation_period_lock_guard_triggers": sum(
                1
                for table_name, trigger_name, _, _
                in RECONCILIATION_PERIOD_LOCK_GUARD_TRIGGERS
                if (table_name, trigger_name) in reconciliation_period_lock_guard_rows
            ),
            "reconciliation_cross_domain_guard_triggers": sum(
                1
                for table_name, trigger_name, _, _, _
                in RECONCILIATION_CROSS_DOMAIN_GUARD_TRIGGERS
                if (table_name, trigger_name) in reconciliation_cross_domain_guard_rows
            ),
        },
        "findings": findings,
    }


async def run_preflight() -> dict[str, Any]:
    engine = create_async_engine(
        settings.async_database_uri,
        pool_pre_ping=True,
        connect_args={
            "server_settings": {
                "application_name": "fip-postgres-runtime-preflight",
            }
        },
    )
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                inventory = await collect_runtime_database_inventory(
                    connection,
                    expected_role=settings.POSTGRES_USER,
                )
                report = build_runtime_preflight_report(inventory)
                report["generated_at"] = datetime.now(timezone.utc).isoformat()
                return report
            finally:
                if transaction.is_active:
                    await transaction.rollback()
    finally:
        await engine.dispose()


def _render_text(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        f'FIP PostgreSQL runtime preflight: {report["status"]}',
        f'Database: {report["database"]["name"]}',
        f'Runtime role: {report["database"]["current_role"]}',
        (
            "Inventory: "
            f'{summary["schemas"]} schemas, {summary["relations"]} relations, '
            f'{summary["sequences"]} sequences, {summary["routines"]} routines, '
            f'{summary["extensions"]} extensions, '
            f'{summary["default_function_execute_grants"]} future function EXECUTE grants, '
            f'{summary["runtime_reachable_triggers"]} runtime-reachable table triggers, '
            f'{summary["enabled_event_triggers"]} enabled event triggers, '
            f'{summary["treasury_source_guard_triggers"]} Treasury source integrity guards, '
            f'{summary["ledger_postings_row_guard_triggers"]} ledger row guards, '
            f'{summary["ledger_postings_truncate_guard"]} ledger TRUNCATE guard, '
            f'{summary["audit_logs_row_guard_triggers"]} audit-log row guards, '
            f'{summary["audit_logs_truncate_guard"]} audit-log TRUNCATE guard, '
            f'{summary["close_run_immutability_guard_triggers"]} period-close evidence immutability guards, '
            f'{summary["journal_reversal_event_guard_triggers"]} journal-reversal event guards, '
            f'{summary["supplier_payment_reconciliation_event_immutability_guard_triggers"]} supplier-payment reconciliation event immutability guards, '
            f'{summary["supplier_payment_reconciliation_ledger_link_immutability_guard_triggers"]} supplier-payment reconciliation ledger-link immutability guards, '
            f'{summary["reconciliation_period_lock_guard_triggers"]} reconciliation period-lock guards, '
            f'{summary["reconciliation_cross_domain_guard_triggers"]} reconciliation cross-domain and source-evidence guards'
        ),
        f'Findings: {summary["critical"]} critical, {summary["warnings"]} warnings',
    ]
    for finding in report["findings"]:
        target = f' [{finding["object"]}]' if finding.get("object") else ""
        lines.append(
            f'{finding["severity"].upper()} {finding["code"]}{target}: {finding["detail"]}'
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run a read-only PostgreSQL runtime-role pre-deployment audit."
    )
    parser.add_argument(
        "--format",
        choices=("text", "json"),
        default="text",
        help="Output format (default: text).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return exit code 1 when any warning remains, as well as for critical findings.",
    )
    args = parser.parse_args(argv)

    try:
        report = asyncio.run(run_preflight())
    except (SQLAlchemyError, RuntimeError, OSError) as exc:
        detail = str(exc)
        for secret in (settings.POSTGRES_PASSWORD, settings.POSTGRES_MIGRATION_PASSWORD or ""):
            if secret:
                detail = detail.replace(secret, "[REDACTED]")
        error_report = {
            "status": "ERROR",
            "error_type": type(exc).__name__,
            "detail": detail,
        }
        print(
            json.dumps(error_report, indent=2, sort_keys=True)
            if args.format == "json"
            else f'FIP PostgreSQL runtime preflight: ERROR ({type(exc).__name__}): {detail}',
            file=sys.stderr,
        )
        return 2

    if args.format == "json":
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_render_text(report))
    has_critical = report["summary"]["critical"] > 0
    has_warnings = report["summary"]["warnings"] > 0
    return 1 if has_critical or (args.strict and has_warnings) else 0


if __name__ == "__main__":
    raise SystemExit(main())
