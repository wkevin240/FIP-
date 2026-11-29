"""Link confirmed bank/receipt reconciliations to posted ledger entries.

Revision ID: 20261129_0037
Revises: 20261129_0036
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261129_0037"
down_revision: Union[str, None] = "20261129_0036"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "bank_reconciliation_ledger_links",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("reconciliation_event_id", sa.String(), nullable=False),
        sa.Column("journal_entry_id", sa.String(), nullable=False),
        sa.Column("link_sequence", sa.Integer(), nullable=False),
        sa.Column("previous_link_id", sa.String(), nullable=True),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "link_sequence > 0",
            name="ck_bank_rec_ledger_links_sequence_positive",
        ),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_bank_rec_ledger_links_idempotency_not_blank",
        ),
        sa.CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_bank_rec_ledger_links_request_hash_sha256",
        ),
        sa.CheckConstraint(
            "evidence_json IS NOT NULL AND jsonb_typeof(evidence_json::jsonb) = 'object'",
            name="ck_bank_rec_ledger_links_evidence_object",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_bank_rec_ledger_links_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reconciliation_event_id"],
            ["bank_reconciliation_events.organization_id", "bank_reconciliation_events.id"],
            name="fk_bank_rec_ledger_links_org_event",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "journal_entry_id"],
            ["journal_entries.organization_id", "journal_entries.id"],
            name="fk_bank_rec_ledger_links_org_journal_entry",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reconciliation_event_id", "previous_link_id"],
            [
                "bank_reconciliation_ledger_links.organization_id",
                "bank_reconciliation_ledger_links.reconciliation_event_id",
                "bank_reconciliation_ledger_links.id",
            ],
            name="fk_bank_rec_ledger_links_previous",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_bank_rec_ledger_links_actor",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            name="uq_bank_rec_ledger_links_org_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "reconciliation_event_id",
            "id",
            name="uq_bank_rec_ledger_links_org_event_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "reconciliation_event_id",
            "link_sequence",
            name="uq_bank_rec_ledger_links_org_event_sequence",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "journal_entry_id",
            name="uq_bank_rec_ledger_links_org_journal_entry",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "reconciliation_event_id",
            "actor_id",
            "idempotency_key",
            name="uq_bank_rec_ledger_links_idempotency",
        ),
    )
    op.create_index(
        "ix_bank_rec_ledger_links_org_event_sequence",
        "bank_reconciliation_ledger_links",
        ["organization_id", "reconciliation_event_id", "link_sequence"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_reconciliation_ledger_link()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_event bank_reconciliation_events%ROWTYPE;
            v_latest_event bank_reconciliation_events%ROWTYPE;
            v_transaction bank_transactions%ROWTYPE;
            v_receipt customer_receipts%ROWTYPE;
            v_bank_account treasury_bank_accounts%ROWTYPE;
            v_import bank_statement_imports%ROWTYPE;
            v_entry journal_entries%ROWTYPE;
            v_period fiscal_periods%ROWTYPE;
            v_last bank_reconciliation_ledger_links%ROWTYPE;
            v_previous_entry_status text;
            v_user_active boolean;
            v_membership_active boolean;
            v_line_count bigint;
            v_posting_count bigint;
            v_mismatch_count bigint;
            v_bank_line_count bigint;
            v_exact_bank_debit_count bigint;
            v_total_debit numeric;
            v_total_credit numeric;
            v_non_bank_debit numeric;
        BEGIN
            -- Match the API lock order: bank transaction before reconciliation event.
            SELECT * INTO v_event
              FROM bank_reconciliation_events
             WHERE organization_id = NEW.organization_id
               AND id = NEW.reconciliation_event_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Reconciliation event is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_transaction
              FROM bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = v_event.bank_transaction_id
             FOR UPDATE;
            IF NOT FOUND OR v_transaction.amount <= 0 THEN
                RAISE EXCEPTION 'Ledger link requires an incoming bank movement'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_event
              FROM bank_reconciliation_events
             WHERE organization_id = NEW.organization_id
               AND id = NEW.reconciliation_event_id
             FOR UPDATE;
            IF NOT FOUND OR v_event.event_type <> 'CONFIRMED' THEN
                RAISE EXCEPTION 'Ledger link requires a confirmed reconciliation event'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_latest_event
              FROM bank_reconciliation_events
             WHERE organization_id = NEW.organization_id
               AND bank_transaction_id = v_event.bank_transaction_id
             ORDER BY event_sequence DESC
             LIMIT 1;
            IF NOT FOUND OR v_latest_event.id <> v_event.id
               OR v_latest_event.event_type <> 'CONFIRMED' THEN
                RAISE EXCEPTION 'Ledger link requires the latest active reconciliation confirmation'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_receipt
              FROM customer_receipts
             WHERE organization_id = NEW.organization_id
               AND id = v_event.receipt_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Linked customer receipt is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_bank_account
              FROM treasury_bank_accounts
             WHERE organization_id = NEW.organization_id
               AND id = v_transaction.treasury_bank_account_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Linked treasury bank account is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_import
              FROM bank_statement_imports
             WHERE organization_id = NEW.organization_id
               AND id = v_transaction.source_import_id
               AND treasury_bank_account_id = v_transaction.treasury_bank_account_id
             FOR SHARE;
            IF NOT FOUND OR v_import.source_content IS NULL
               OR v_import.source_size_bytes <> octet_length(v_import.source_content) THEN
                RAISE EXCEPTION 'Original bank statement evidence is unavailable or inconsistent'
                    USING ERRCODE = '23514';
            END IF;

            IF v_transaction.amount IS DISTINCT FROM v_receipt.amount
               OR v_receipt.currency_code IS DISTINCT FROM v_bank_account.currency_code THEN
                RAISE EXCEPTION 'Bank movement and receipt amount/currency do not match'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.actor_id = v_event.actor_id THEN
                RAISE EXCEPTION 'Reconciliation confirmer cannot create the ledger link'
                    USING ERRCODE = '23514';
            END IF;

            SELECT app_user.is_active, membership.is_active
              INTO v_user_active, v_membership_active
              FROM users AS app_user
              JOIN organization_memberships AS membership
                ON membership.user_id = app_user.id
             WHERE app_user.id = NEW.actor_id
               AND membership.organization_id = NEW.organization_id
             FOR SHARE OF app_user, membership;
            IF NOT FOUND OR v_user_active IS NOT TRUE OR v_membership_active IS NOT TRUE THEN
                RAISE EXCEPTION 'Ledger-link actor must be an active member of the same tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_entry
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.journal_entry_id
             FOR UPDATE;
            IF NOT FOUND OR v_entry.status::text <> 'POSTED'
               OR v_entry.posted_at IS NULL
               OR v_entry.posted_by IS NULL
               OR v_entry.created_by IS NULL
               OR v_entry.created_by = v_entry.posted_by THEN
                RAISE EXCEPTION 'Ledger link requires a posted journal entry with maker-checker metadata'
                    USING ERRCODE = '23514';
            END IF;
            IF v_entry.entry_date IS DISTINCT FROM v_transaction.transaction_date THEN
                RAISE EXCEPTION 'Journal entry date must equal the bank transaction date'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_period
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id
               AND id = v_entry.fiscal_period_id;
            IF NOT FOUND OR v_entry.entry_date < v_period.start_date
               OR v_entry.entry_date > v_period.end_date THEN
                RAISE EXCEPTION 'Journal entry date is outside its tenant-owned fiscal period'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_last
              FROM bank_reconciliation_ledger_links
             WHERE organization_id = NEW.organization_id
               AND reconciliation_event_id = NEW.reconciliation_event_id
             ORDER BY link_sequence DESC
             LIMIT 1
             FOR UPDATE;
            IF FOUND THEN
                IF NEW.link_sequence <> v_last.link_sequence + 1
                   OR NEW.previous_link_id IS DISTINCT FROM v_last.id THEN
                    RAISE EXCEPTION 'Ledger-link sequence or predecessor is invalid'
                        USING ERRCODE = '23514';
                END IF;
                SELECT status::text INTO v_previous_entry_status
                  FROM journal_entries
                 WHERE organization_id = NEW.organization_id
                   AND id = v_last.journal_entry_id
                 FOR UPDATE;
                IF v_previous_entry_status IS DISTINCT FROM 'REVERSED' THEN
                    RAISE EXCEPTION 'Previous linked journal entry must be reversed before replacement'
                        USING ERRCODE = '23514';
                END IF;
            ELSE
                IF NEW.link_sequence <> 1 OR NEW.previous_link_id IS NOT NULL THEN
                    RAISE EXCEPTION 'First ledger link must start at sequence one'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            SELECT COUNT(*) INTO v_line_count
              FROM journal_entry_lines
             WHERE journal_entry_id = NEW.journal_entry_id;

            SELECT COUNT(*) INTO v_posting_count
              FROM ledger_postings
             WHERE organization_id = NEW.organization_id
               AND journal_entry_id = NEW.journal_entry_id;

            SELECT COUNT(*) INTO v_mismatch_count
              FROM journal_entry_lines AS journal_line
              LEFT JOIN ledger_postings AS posting
                ON posting.organization_id = NEW.organization_id
               AND posting.journal_entry_id = NEW.journal_entry_id
               AND posting.journal_entry_line_id = journal_line.id
             WHERE journal_line.journal_entry_id = NEW.journal_entry_id
               AND (
                    posting.id IS NULL
                    OR posting.account_id IS DISTINCT FROM journal_line.account_id
                    OR posting.debit IS DISTINCT FROM journal_line.debit
                    OR posting.credit IS DISTINCT FROM journal_line.credit
               );

            SELECT
                COUNT(*) FILTER (
                    WHERE account_id = v_bank_account.ledger_account_id
                ),
                COUNT(*) FILTER (
                    WHERE account_id = v_bank_account.ledger_account_id
                      AND debit = v_transaction.amount
                      AND credit = 0
                ),
                COALESCE(SUM(debit), 0),
                COALESCE(SUM(credit), 0),
                COALESCE(
                    SUM(debit) FILTER (
                        WHERE account_id <> v_bank_account.ledger_account_id
                    ),
                    0
                )
              INTO
                v_bank_line_count,
                v_exact_bank_debit_count,
                v_total_debit,
                v_total_credit,
                v_non_bank_debit
              FROM ledger_postings
             WHERE organization_id = NEW.organization_id
               AND journal_entry_id = NEW.journal_entry_id;

            IF v_line_count < 2
               OR v_line_count <> v_posting_count
               OR v_mismatch_count <> 0 THEN
                RAISE EXCEPTION 'Ledger postings do not reproduce all journal-entry lines'
                    USING ERRCODE = '23514';
            END IF;

            IF v_bank_line_count <> 1
               OR v_exact_bank_debit_count <> 1
               OR v_total_debit <> v_transaction.amount
               OR v_total_credit <> v_transaction.amount
               OR v_non_bank_debit <> 0 THEN
                RAISE EXCEPTION 'Posted entry must debit the mapped bank account once and credit the same total'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_reject_bank_reconciliation_ledger_link_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'Bank reconciliation ledger links are append-only'
                USING ERRCODE = '55000';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_reconciliation_ledger_link_guard
        BEFORE INSERT ON bank_reconciliation_ledger_links
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_bank_reconciliation_ledger_link();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_reconciliation_ledger_link_immutable
        BEFORE UPDATE OR DELETE ON bank_reconciliation_ledger_links
        FOR EACH ROW
        EXECUTE FUNCTION fip_reject_bank_reconciliation_ledger_link_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_reconciliation_ledger_link_no_truncate
        BEFORE TRUNCATE ON bank_reconciliation_ledger_links
        FOR EACH STATEMENT
        EXECUTE FUNCTION fip_reject_bank_reconciliation_ledger_link_mutation();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bank_reconciliation_ledger_link_no_truncate ON bank_reconciliation_ledger_links"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bank_reconciliation_ledger_link_immutable ON bank_reconciliation_ledger_links"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bank_reconciliation_ledger_link_guard ON bank_reconciliation_ledger_links"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS fip_reject_bank_reconciliation_ledger_link_mutation()"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS fip_guard_bank_reconciliation_ledger_link()"
    )
    op.drop_index(
        "ix_bank_rec_ledger_links_org_event_sequence",
        table_name="bank_reconciliation_ledger_links",
    )
    op.drop_table("bank_reconciliation_ledger_links")
