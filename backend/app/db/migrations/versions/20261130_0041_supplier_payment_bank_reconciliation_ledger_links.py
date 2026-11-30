"""Link confirmed supplier-payment bank reconciliations to existing posted entries.

Revision ID: 20261130_0041
Revises: 20261130_0040
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261130_0041"
down_revision: Union[str, None] = "20261130_0040"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "supplier_payment_bank_reconciliation_ledger_links",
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
            name="ck_supplier_payment_bank_rec_ledger_links_sequence_positive",
        ),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_supplier_payment_bank_rec_ledger_links_idempotency_not_blank",
        ),
        sa.CheckConstraint(
            "request_hash ~ '^[0-9a-f]{64}$'",
            name="ck_supplier_payment_bank_rec_ledger_links_request_hash_sha256",
        ),
        sa.CheckConstraint(
            "evidence_json IS NOT NULL AND jsonb_typeof(evidence_json::jsonb) = 'object'",
            name="ck_supplier_payment_bank_rec_ledger_links_evidence_object",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_supplier_payment_bank_rec_ledger_links_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reconciliation_event_id"],
            [
                "supplier_payment_bank_reconciliation_events.organization_id",
                "supplier_payment_bank_reconciliation_events.id",
            ],
            name="fk_supplier_payment_bank_rec_ledger_links_org_event",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "journal_entry_id"],
            ["journal_entries.organization_id", "journal_entries.id"],
            name="fk_supplier_payment_bank_rec_ledger_links_org_journal_entry",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "reconciliation_event_id", "previous_link_id"],
            [
                "supplier_payment_bank_reconciliation_ledger_links.organization_id",
                "supplier_payment_bank_reconciliation_ledger_links.reconciliation_event_id",
                "supplier_payment_bank_reconciliation_ledger_links.id",
            ],
            name="fk_supplier_payment_bank_rec_ledger_links_previous",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_supplier_payment_bank_rec_ledger_links_actor",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            name="uq_supplier_payment_bank_rec_ledger_links_org_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "reconciliation_event_id",
            "id",
            name="uq_supplier_payment_bank_rec_ledger_links_org_event_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "reconciliation_event_id",
            "link_sequence",
            name="uq_supplier_payment_bank_rec_ledger_links_org_event_sequence",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "journal_entry_id",
            name="uq_supplier_payment_bank_rec_ledger_links_org_journal_entry",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "reconciliation_event_id",
            "actor_id",
            "idempotency_key",
            name="uq_supplier_payment_bank_rec_ledger_links_idempotency",
        ),
    )
    op.create_index(
        "ix_supplier_payment_bank_rec_ledger_links_org_event_sequence",
        "supplier_payment_bank_reconciliation_ledger_links",
        ["organization_id", "reconciliation_event_id", "link_sequence"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_payment_bank_reconciliation_ledger_link()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_event supplier_payment_bank_reconciliation_events%ROWTYPE;
            v_proposal_event supplier_payment_bank_reconciliation_events%ROWTYPE;
            v_latest_event supplier_payment_bank_reconciliation_events%ROWTYPE;
            v_transaction bank_transactions%ROWTYPE;
            v_payment supplier_payments%ROWTYPE;
            v_bank_account treasury_bank_accounts%ROWTYPE;
            v_import bank_statement_imports%ROWTYPE;
            v_line bank_statement_import_lines%ROWTYPE;
            v_entry journal_entries%ROWTYPE;
            v_period fiscal_periods%ROWTYPE;
            v_last supplier_payment_bank_reconciliation_ledger_links%ROWTYPE;
            v_previous_entry_status text;
            v_user_active boolean;
            v_membership_active boolean;
            v_line_count bigint;
            v_posting_count bigint;
            v_mismatch_count bigint;
            v_bank_line_count bigint;
            v_exact_bank_credit_count bigint;
            v_total_debit numeric;
            v_total_credit numeric;
            v_non_bank_credit numeric;
        BEGIN
            SELECT * INTO v_event
              FROM supplier_payment_bank_reconciliation_events
             WHERE organization_id = NEW.organization_id
               AND id = NEW.reconciliation_event_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier reconciliation event is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_transaction
              FROM bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = v_event.bank_transaction_id
             FOR UPDATE;
            IF NOT FOUND OR v_transaction.amount >= 0 THEN
                RAISE EXCEPTION 'Supplier ledger link requires an outgoing bank debit'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_event
              FROM supplier_payment_bank_reconciliation_events
             WHERE organization_id = NEW.organization_id
               AND id = NEW.reconciliation_event_id
             FOR UPDATE;
            IF NOT FOUND OR v_event.event_type <> 'CONFIRMED' THEN
                RAISE EXCEPTION 'Supplier ledger link requires a confirmed reconciliation event'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_proposal_event
              FROM supplier_payment_bank_reconciliation_events
             WHERE organization_id = NEW.organization_id
               AND bank_transaction_id = v_transaction.id
               AND id = v_event.previous_event_id
             FOR SHARE;
            IF NOT FOUND OR v_proposal_event.event_type <> 'PROPOSED'
               OR v_proposal_event.evidence_json IS NULL THEN
                RAISE EXCEPTION 'Confirmed supplier reconciliation has no proposal evidence'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_latest_event
              FROM supplier_payment_bank_reconciliation_events
             WHERE organization_id = NEW.organization_id
               AND bank_transaction_id = v_transaction.id
             ORDER BY event_sequence DESC
             LIMIT 1;
            IF NOT FOUND OR v_latest_event.id <> v_event.id
               OR v_latest_event.event_type <> 'CONFIRMED' THEN
                RAISE EXCEPTION 'Supplier ledger link requires the latest active confirmation'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_payment
              FROM supplier_payments
             WHERE organization_id = NEW.organization_id
               AND id = v_event.supplier_payment_id
             FOR UPDATE;
            IF NOT FOUND OR v_payment.payment_method <> 'BANK_TRANSFER' THEN
                RAISE EXCEPTION 'Supplier payment is not an eligible bank-transfer payment'
                    USING ERRCODE = '23514';
            END IF;
            IF EXISTS (
                SELECT 1 FROM supplier_payment_reversals reversal
                 WHERE reversal.organization_id = NEW.organization_id
                   AND reversal.payment_id = v_payment.id
            ) THEN
                RAISE EXCEPTION 'Reversed supplier payment cannot be linked to the ledger'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_bank_account
              FROM treasury_bank_accounts
             WHERE organization_id = NEW.organization_id
               AND id = v_transaction.treasury_bank_account_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier bank account is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            IF abs(v_transaction.amount) IS DISTINCT FROM v_payment.amount
               OR v_transaction.transaction_date IS DISTINCT FROM v_payment.payment_date
               OR v_bank_account.currency_code IS DISTINCT FROM v_payment.currency_code THEN
                RAISE EXCEPTION 'Supplier payment and bank debit amount/date/currency do not match'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_import
              FROM bank_statement_imports
             WHERE organization_id = NEW.organization_id
               AND id = v_transaction.source_import_id
               AND treasury_bank_account_id = v_transaction.treasury_bank_account_id
             FOR SHARE;
            IF NOT FOUND OR v_import.source_content IS NULL
               OR v_import.source_size_bytes IS DISTINCT FROM octet_length(v_import.source_content) THEN
                RAISE EXCEPTION 'Original supplier bank statement evidence is unavailable or inconsistent'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_line
              FROM bank_statement_import_lines
             WHERE organization_id = NEW.organization_id
               AND statement_import_id = v_transaction.source_import_id
               AND bank_transaction_id = v_transaction.id
               AND external_id = v_transaction.external_id
             FOR SHARE;
            IF NOT FOUND OR v_line.status <> 'IMPORTED'
               OR v_line.row_hash IS DISTINCT FROM v_transaction.row_hash THEN
                RAISE EXCEPTION 'Imported supplier bank statement row is unavailable or inconsistent'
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
                RAISE EXCEPTION 'Supplier ledger-link actor must be an active member of the same tenant'
                    USING ERRCODE = '23514';
            END IF;
            IF NEW.actor_id = v_event.actor_id THEN
                RAISE EXCEPTION 'Reconciliation confirmer cannot create the supplier ledger link'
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
                RAISE EXCEPTION 'Supplier ledger link requires a POSTED journal entry with maker-checker metadata'
                    USING ERRCODE = '23514';
            END IF;
            IF v_entry.entry_date IS DISTINCT FROM v_transaction.transaction_date THEN
                RAISE EXCEPTION 'Supplier journal entry date must equal the bank transaction date'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_period
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id
               AND id = v_entry.fiscal_period_id;
            IF NOT FOUND OR v_entry.entry_date < v_period.start_date
               OR v_entry.entry_date > v_period.end_date THEN
                RAISE EXCEPTION 'Supplier journal entry date is outside its tenant fiscal period'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_last
              FROM supplier_payment_bank_reconciliation_ledger_links
             WHERE organization_id = NEW.organization_id
               AND reconciliation_event_id = NEW.reconciliation_event_id
             ORDER BY link_sequence DESC
             LIMIT 1
             FOR UPDATE;
            IF FOUND THEN
                IF NEW.link_sequence <> v_last.link_sequence + 1
                   OR NEW.previous_link_id IS DISTINCT FROM v_last.id THEN
                    RAISE EXCEPTION 'Supplier ledger-link sequence or predecessor is invalid'
                        USING ERRCODE = '23514';
                END IF;
                SELECT status::text INTO v_previous_entry_status
                  FROM journal_entries
                 WHERE organization_id = NEW.organization_id
                   AND id = v_last.journal_entry_id
                 FOR UPDATE;
                IF v_previous_entry_status IS DISTINCT FROM 'REVERSED' THEN
                    RAISE EXCEPTION 'Previous supplier-linked journal entry must be reversed before replacement'
                        USING ERRCODE = '23514';
                END IF;
            ELSE
                IF NEW.link_sequence <> 1 OR NEW.previous_link_id IS NOT NULL THEN
                    RAISE EXCEPTION 'First supplier ledger link must start at sequence one'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.evidence_json::jsonb #>> '{reconciliation_event_id}' IS DISTINCT FROM v_event.id
               OR NEW.evidence_json::jsonb #>> '{payment,payment_id}' IS DISTINCT FROM v_payment.id
               OR NEW.evidence_json::jsonb #>> '{payment,supplier_id}' IS DISTINCT FROM v_payment.supplier_id
               OR NEW.evidence_json::jsonb #>> '{payment,supplier_code_snapshot}' IS DISTINCT FROM v_payment.supplier_code_snapshot
               OR NEW.evidence_json::jsonb #>> '{payment,supplier_name_snapshot}' IS DISTINCT FROM v_payment.supplier_name_snapshot
               OR NEW.evidence_json::jsonb #>> '{payment,payment_reference}' IS DISTINCT FROM v_payment.payment_reference
               OR NEW.evidence_json::jsonb #>> '{payment,payment_date}' IS DISTINCT FROM v_payment.payment_date::text
               OR (NEW.evidence_json::jsonb #>> '{payment,amount}')::numeric IS DISTINCT FROM v_payment.amount
               OR NEW.evidence_json::jsonb #>> '{payment,currency_code}' IS DISTINCT FROM v_payment.currency_code
               OR NEW.evidence_json::jsonb #>> '{bank,bank_transaction_id}' IS DISTINCT FROM v_transaction.id
               OR NEW.evidence_json::jsonb #>> '{bank,treasury_bank_account_id}' IS DISTINCT FROM v_transaction.treasury_bank_account_id
               OR NEW.evidence_json::jsonb #>> '{bank,ledger_account_id}' IS DISTINCT FROM v_bank_account.ledger_account_id
               OR NEW.evidence_json::jsonb #>> '{bank,transaction_date}' IS DISTINCT FROM v_transaction.transaction_date::text
               OR (NEW.evidence_json::jsonb #>> '{bank,signed_amount}')::numeric IS DISTINCT FROM v_transaction.amount
               OR NEW.evidence_json::jsonb #>> '{bank,currency_code}' IS DISTINCT FROM v_bank_account.currency_code
               OR NEW.evidence_json::jsonb #>> '{bank,external_id}' IS DISTINCT FROM v_transaction.external_id
               OR NEW.evidence_json::jsonb #>> '{bank,reference}' IS DISTINCT FROM v_transaction.reference
               OR NEW.evidence_json::jsonb #>> '{bank,source_import_id}' IS DISTINCT FROM v_import.id
               OR NEW.evidence_json::jsonb #>> '{bank,source_content_hash}' IS DISTINCT FROM v_import.content_hash
               OR NEW.evidence_json::jsonb #>> '{bank,source_line_number}' IS DISTINCT FROM v_line.line_number::text
               OR NEW.evidence_json::jsonb #>> '{bank,source_row_hash}' IS DISTINCT FROM v_line.row_hash
               OR v_proposal_event.evidence_json::jsonb #>> '{payment,payment_id}' IS DISTINCT FROM v_payment.id
               OR v_proposal_event.evidence_json::jsonb #>> '{payment,supplier_id}' IS DISTINCT FROM v_payment.supplier_id
               OR v_proposal_event.evidence_json::jsonb #>> '{payment,supplier_code_snapshot}' IS DISTINCT FROM v_payment.supplier_code_snapshot
               OR v_proposal_event.evidence_json::jsonb #>> '{payment,supplier_name_snapshot}' IS DISTINCT FROM v_payment.supplier_name_snapshot
               OR v_proposal_event.evidence_json::jsonb #>> '{payment,payment_reference}' IS DISTINCT FROM v_payment.payment_reference
               OR v_proposal_event.evidence_json::jsonb #>> '{payment,payment_date}' IS DISTINCT FROM v_payment.payment_date::text
               OR (v_proposal_event.evidence_json::jsonb #>> '{payment,amount}')::numeric IS DISTINCT FROM v_payment.amount
               OR v_proposal_event.evidence_json::jsonb #>> '{payment,currency_code}' IS DISTINCT FROM v_payment.currency_code
               OR v_proposal_event.evidence_json::jsonb #>> '{bank,bank_transaction_id}' IS DISTINCT FROM v_transaction.id
               OR v_proposal_event.evidence_json::jsonb #>> '{bank,treasury_bank_account_id}' IS DISTINCT FROM v_transaction.treasury_bank_account_id
               OR v_proposal_event.evidence_json::jsonb #>> '{bank,transaction_date}' IS DISTINCT FROM v_transaction.transaction_date::text
               OR (v_proposal_event.evidence_json::jsonb #>> '{bank,amount}')::numeric IS DISTINCT FROM v_transaction.amount
               OR v_proposal_event.evidence_json::jsonb #>> '{bank,currency_code}' IS DISTINCT FROM v_bank_account.currency_code
               OR v_proposal_event.evidence_json::jsonb #>> '{bank,source_import_id}' IS DISTINCT FROM v_import.id
               OR v_proposal_event.evidence_json::jsonb #>> '{bank,source_format_version}' IS DISTINCT FROM v_import.format_version
               OR v_proposal_event.evidence_json::jsonb #>> '{bank,source_content_hash}' IS DISTINCT FROM v_import.content_hash
               OR v_proposal_event.evidence_json::jsonb #>> '{bank,source_line_number}' IS DISTINCT FROM v_line.line_number::text
               OR v_proposal_event.evidence_json::jsonb #>> '{bank,source_row_hash}' IS DISTINCT FROM v_line.row_hash
               OR NEW.evidence_json::jsonb #>> '{journal_entry,id}' IS DISTINCT FROM v_entry.id
               OR NEW.evidence_json::jsonb #>> '{journal_entry,entry_date}' IS DISTINCT FROM v_entry.entry_date::text
               OR NEW.evidence_json::jsonb #>> '{journal_entry,status}' IS DISTINCT FROM v_entry.status::text
               OR NEW.evidence_json::jsonb #>> '{journal_entry,posted_by}' IS DISTINCT FROM v_entry.posted_by
               OR NEW.evidence_json::jsonb #>> '{journal_entry,created_by}' IS DISTINCT FROM v_entry.created_by
               OR NEW.evidence_json::jsonb #>> '{verification,source_sha256_verified}' IS DISTINCT FROM 'true'
               OR NEW.evidence_json::jsonb #>> '{verification,journal_lines_match_ledger_postings}' IS DISTINCT FROM 'true' THEN
                RAISE EXCEPTION 'Supplier ledger-link evidence snapshot does not match immutable source records'
                    USING ERRCODE = '23514';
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
                COUNT(*) FILTER (WHERE account_id = v_bank_account.ledger_account_id),
                COUNT(*) FILTER (
                    WHERE account_id = v_bank_account.ledger_account_id
                      AND credit = abs(v_transaction.amount)
                      AND debit = 0
                ),
                COALESCE(SUM(debit), 0),
                COALESCE(SUM(credit), 0),
                COALESCE(
                    SUM(credit) FILTER (WHERE account_id <> v_bank_account.ledger_account_id),
                    0
                )
              INTO
                v_bank_line_count,
                v_exact_bank_credit_count,
                v_total_debit,
                v_total_credit,
                v_non_bank_credit
              FROM ledger_postings
             WHERE organization_id = NEW.organization_id
               AND journal_entry_id = NEW.journal_entry_id;

            IF v_line_count < 2
               OR v_line_count <> v_posting_count
               OR v_mismatch_count <> 0 THEN
                RAISE EXCEPTION 'Ledger postings do not reproduce all supplier journal-entry lines'
                    USING ERRCODE = '23514';
            END IF;

            IF v_bank_line_count <> 1
               OR v_exact_bank_credit_count <> 1
               OR v_total_debit <> abs(v_transaction.amount)
               OR v_total_credit <> abs(v_transaction.amount)
               OR v_non_bank_credit <> 0 THEN
                RAISE EXCEPTION 'Supplier journal entry must credit the mapped bank account once and balance the same total'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_cross_domain_reconciliation_ledger_link()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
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
        $$;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_reconciliation_linked_entry_reversal()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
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
        $$;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_reject_supplier_payment_bank_reconciliation_ledger_link_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'Supplier payment bank reconciliation ledger links are append-only'
                USING ERRCODE = '55000';
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_bank_reconciliation_ledger_link_guard
        BEFORE INSERT ON supplier_payment_bank_reconciliation_ledger_links
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_payment_bank_reconciliation_ledger_link();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_bank_reconciliation_ledger_link_z_cross_domain_guard
        BEFORE INSERT ON supplier_payment_bank_reconciliation_ledger_links
        FOR EACH ROW EXECUTE FUNCTION fip_guard_cross_domain_reconciliation_ledger_link();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_reconciliation_ledger_link_z_cross_domain_guard
        BEFORE INSERT ON bank_reconciliation_ledger_links
        FOR EACH ROW EXECUTE FUNCTION fip_guard_cross_domain_reconciliation_ledger_link();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_reconciliation_linked_entry_reversal_guard
        BEFORE INSERT ON supplier_payment_bank_reconciliation_events
        FOR EACH ROW WHEN (NEW.event_type = 'REVERSED')
        EXECUTE FUNCTION fip_guard_supplier_reconciliation_linked_entry_reversal();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_bank_reconciliation_ledger_links_immutable
        BEFORE UPDATE OR DELETE ON supplier_payment_bank_reconciliation_ledger_links
        FOR EACH ROW EXECUTE FUNCTION fip_reject_supplier_payment_bank_reconciliation_ledger_link_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_bank_reconciliation_ledger_links_no_truncate
        BEFORE TRUNCATE ON supplier_payment_bank_reconciliation_ledger_links
        FOR EACH STATEMENT EXECUTE FUNCTION fip_reject_supplier_payment_bank_reconciliation_ledger_link_mutation();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_supplier_payment_bank_reconciliation_ledger_links_no_truncate ON supplier_payment_bank_reconciliation_ledger_links"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_supplier_payment_bank_reconciliation_ledger_links_immutable ON supplier_payment_bank_reconciliation_ledger_links"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_supplier_payment_reconciliation_linked_entry_reversal_guard ON supplier_payment_bank_reconciliation_events"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bank_reconciliation_ledger_link_z_cross_domain_guard ON bank_reconciliation_ledger_links"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_supplier_payment_bank_reconciliation_ledger_link_z_cross_domain_guard ON supplier_payment_bank_reconciliation_ledger_links"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_supplier_payment_bank_reconciliation_ledger_link_guard ON supplier_payment_bank_reconciliation_ledger_links"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_reject_supplier_payment_bank_reconciliation_ledger_link_mutation()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_supplier_reconciliation_linked_entry_reversal()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_cross_domain_reconciliation_ledger_link()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_supplier_payment_bank_reconciliation_ledger_link()")
    op.drop_index(
        "ix_supplier_payment_bank_rec_ledger_links_org_event_sequence",
        table_name="supplier_payment_bank_reconciliation_ledger_links",
    )
    op.drop_table("supplier_payment_bank_reconciliation_ledger_links")
