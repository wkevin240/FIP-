"""Require verified original statement evidence for customer reconciliation proposals.

Revision ID: 20261202_0066
Revises: 20261202_0065

Customer receipt matching previously exposed source availability metadata but
did not require the retained bytes and exact imported row before a proposal
could be persisted. This guard repeats those provenance checks in PostgreSQL,
including SHA-256 verification using PostgreSQL 15's built-in sha256(bytea).
"""

from typing import Sequence, Union

from alembic import op

from app.db.migration_runtime_role import configured_runtime_role_sql


revision: str = "20261202_0066"
down_revision: Union[str, None] = "20261202_0065"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.fip_guard_customer_reconciliation_source_evidence()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY INVOKER
        SET search_path = pg_catalog, public
        AS $$
        DECLARE
            v_transaction public.bank_transactions%ROWTYPE;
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
               OR NEW.evidence_json::jsonb #>> '{verification,source_sha256_verified}' IS DISTINCT FROM 'true'
               OR NEW.evidence_json::jsonb #>> '{verification,source_line_provenance_verified}'
                    IS DISTINCT FROM 'true' THEN
                RAISE EXCEPTION
                    'Customer reconciliation evidence does not match the retained source import and row'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_01_bank_reconciliation_source_evidence_guard
        BEFORE INSERT ON public.bank_reconciliation_events
        FOR EACH ROW
        EXECUTE FUNCTION public.fip_guard_customer_reconciliation_source_evidence()
        """
    )

    _, runtime_role_identifier, _ = configured_runtime_role_sql()
    op.execute(
        "REVOKE ALL ON FUNCTION public.fip_guard_customer_reconciliation_source_evidence() FROM PUBLIC"
    )
    op.execute(
        "GRANT EXECUTE ON FUNCTION public.fip_guard_customer_reconciliation_source_evidence() "
        f"TO {runtime_role_identifier}"
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TRIGGER IF EXISTS trg_01_bank_reconciliation_source_evidence_guard
        ON public.bank_reconciliation_events
        """
    )
    op.execute(
        """
        DROP FUNCTION IF EXISTS public.fip_guard_customer_reconciliation_source_evidence()
        """
    )
