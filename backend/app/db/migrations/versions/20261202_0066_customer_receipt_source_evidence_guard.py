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
