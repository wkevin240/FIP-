"""Add append-only supplier-payment bank reconciliation events.

Revision ID: 20261130_0040
Revises: 20261130_0039
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261130_0040"
down_revision: Union[str, None] = "20261130_0039"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "supplier_payment_bank_reconciliation_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("bank_transaction_id", sa.String(), nullable=False),
        sa.Column("supplier_payment_id", sa.String(), nullable=False),
        sa.Column("event_sequence", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("previous_event_id", sa.String(), nullable=True),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("matching_basis", sa.String(length=32), nullable=True),
        sa.Column("evidence_json", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "event_sequence > 0",
            name="ck_supplier_payment_bank_rec_events_sequence_positive",
        ),
        sa.CheckConstraint(
            "event_type IN ('PROPOSED', 'CONFIRMED', 'REJECTED', 'REVERSED')",
            name="ck_supplier_payment_bank_rec_events_type",
        ),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_supplier_payment_bank_rec_events_idempotency_not_blank",
        ),
        sa.CheckConstraint(
            "(event_type = 'PROPOSED' AND matching_basis IN ('REFERENCE_AMOUNT_DATE', 'AMOUNT_DATE') "
            "AND evidence_json IS NOT NULL) OR "
            "(event_type <> 'PROPOSED' AND matching_basis IS NULL AND evidence_json IS NULL)",
            name="ck_supplier_payment_bank_rec_events_proposal_evidence",
        ),
        sa.CheckConstraint(
            "(event_type IN ('REJECTED', 'REVERSED') AND reason IS NOT NULL AND length(trim(reason)) > 0) "
            "OR (event_type IN ('PROPOSED', 'CONFIRMED') AND reason IS NULL)",
            name="ck_supplier_payment_bank_rec_events_reason",
        ),
        sa.CheckConstraint(
            "evidence_json IS NULL OR jsonb_typeof(evidence_json::jsonb) = 'object'",
            name="ck_supplier_payment_bank_rec_events_evidence_object",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_supplier_payment_bank_rec_events_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "bank_transaction_id"],
            ["bank_transactions.organization_id", "bank_transactions.id"],
            name="fk_supplier_payment_bank_rec_events_bank_transaction",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "supplier_payment_id"],
            ["supplier_payments.organization_id", "supplier_payments.id"],
            name="fk_supplier_payment_bank_rec_events_payment",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "bank_transaction_id", "previous_event_id"],
            [
                "supplier_payment_bank_reconciliation_events.organization_id",
                "supplier_payment_bank_reconciliation_events.bank_transaction_id",
                "supplier_payment_bank_reconciliation_events.id",
            ],
            name="fk_supplier_payment_bank_rec_events_previous",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_supplier_payment_bank_rec_events_actor",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "id",
            name="uq_supplier_payment_bank_rec_events_org_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "bank_transaction_id",
            "id",
            name="uq_supplier_payment_bank_rec_events_org_transaction_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "bank_transaction_id",
            "event_sequence",
            name="uq_supplier_payment_bank_rec_events_org_transaction_sequence",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "bank_transaction_id",
            "actor_id",
            "idempotency_key",
            name="uq_supplier_payment_bank_rec_events_idempotency",
        ),
    )
    op.create_index(
        "ix_supplier_payment_bank_rec_events_org_payment_sequence",
        "supplier_payment_bank_reconciliation_events",
        ["organization_id", "supplier_payment_id", "event_sequence"],
    )
    op.create_index(
        "ix_supplier_payment_bank_rec_events_org_transaction_sequence",
        "supplier_payment_bank_reconciliation_events",
        ["organization_id", "bank_transaction_id", "event_sequence"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_payment_bank_reconciliation_event()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_transaction bank_transactions%ROWTYPE;
            v_payment supplier_payments%ROWTYPE;
            v_bank_account treasury_bank_accounts%ROWTYPE;
            v_import bank_statement_imports%ROWTYPE;
            v_line bank_statement_import_lines%ROWTYPE;
            v_last supplier_payment_bank_reconciliation_events%ROWTYPE;
            v_has_last boolean;
            v_user_active boolean;
            v_membership_active boolean;
            v_payment_already_active boolean;
            v_customer_match_active boolean;
            v_reference_matches boolean;
        BEGIN
            SELECT * INTO v_transaction
              FROM bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = NEW.bank_transaction_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier reconciliation bank transaction is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_payment
              FROM supplier_payments
             WHERE organization_id = NEW.organization_id
               AND id = NEW.supplier_payment_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier payment is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_bank_account
              FROM treasury_bank_accounts
             WHERE organization_id = NEW.organization_id
               AND id = v_transaction.treasury_bank_account_id
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Treasury bank account is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            IF v_transaction.amount >= 0
               OR abs(v_transaction.amount) IS DISTINCT FROM v_payment.amount
               OR v_transaction.transaction_date IS DISTINCT FROM v_payment.payment_date
               OR v_bank_account.currency_code IS DISTINCT FROM v_payment.currency_code
               OR v_payment.payment_method <> 'BANK_TRANSFER' THEN
                RAISE EXCEPTION 'Supplier reconciliation requires an exact negative bank debit, date and account currency'
                    USING ERRCODE = '23514';
            END IF;

            IF EXISTS (
                SELECT 1 FROM supplier_payment_reversals reversal
                 WHERE reversal.organization_id = NEW.organization_id
                   AND reversal.payment_id = NEW.supplier_payment_id
            ) THEN
                RAISE EXCEPTION 'Reversed supplier payment cannot be reconciled'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_import
              FROM bank_statement_imports
             WHERE organization_id = NEW.organization_id
               AND id = v_transaction.source_import_id
               AND treasury_bank_account_id = v_transaction.treasury_bank_account_id
             FOR SHARE;
            IF NOT FOUND
               OR v_import.source_content IS NULL
               OR v_import.source_size_bytes IS DISTINCT FROM octet_length(v_import.source_content) THEN
                RAISE EXCEPTION 'Original bank statement bytes are unavailable or inconsistent'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_line
              FROM bank_statement_import_lines
             WHERE organization_id = NEW.organization_id
               AND statement_import_id = v_transaction.source_import_id
               AND bank_transaction_id = v_transaction.id
               AND external_id = v_transaction.external_id
             FOR SHARE;
            IF NOT FOUND
               OR v_line.status <> 'IMPORTED'
               OR v_line.row_hash IS DISTINCT FROM v_transaction.row_hash THEN
                RAISE EXCEPTION 'Imported bank statement source line is unavailable or inconsistent'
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
                RAISE EXCEPTION 'Supplier reconciliation actor must be an active member of the same tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_last
              FROM supplier_payment_bank_reconciliation_events
             WHERE organization_id = NEW.organization_id
               AND bank_transaction_id = NEW.bank_transaction_id
             ORDER BY event_sequence DESC
             LIMIT 1
             FOR UPDATE;
            v_has_last := FOUND;

            IF v_has_last THEN
                IF NEW.event_sequence <> v_last.event_sequence + 1
                   OR NEW.previous_event_id IS DISTINCT FROM v_last.id THEN
                    RAISE EXCEPTION 'Supplier reconciliation event sequence or predecessor is invalid'
                        USING ERRCODE = '23514';
                END IF;
            ELSE
                IF NEW.event_sequence <> 1 OR NEW.previous_event_id IS NOT NULL THEN
                    RAISE EXCEPTION 'First supplier reconciliation event must start at sequence one'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.event_type = 'PROPOSED' THEN
                IF v_has_last AND v_last.event_type NOT IN ('REJECTED', 'REVERSED') THEN
                    RAISE EXCEPTION 'Only a rejected or reversed supplier reconciliation can be proposed again'
                        USING ERRCODE = '23514';
                END IF;

                v_reference_matches :=
                    COALESCE(v_transaction.reference = v_payment.payment_reference, FALSE)
                    OR COALESCE(v_transaction.external_id = v_payment.payment_reference, FALSE);
                IF (NEW.matching_basis = 'REFERENCE_AMOUNT_DATE' AND NOT v_reference_matches)
                   OR (NEW.matching_basis = 'AMOUNT_DATE' AND v_reference_matches) THEN
                    RAISE EXCEPTION 'Supplier reconciliation matching basis does not match the bank reference evidence'
                        USING ERRCODE = '23514';
                END IF;

                IF NEW.evidence_json::jsonb #>> '{payment,payment_id}' IS DISTINCT FROM v_payment.id
                   OR NEW.evidence_json::jsonb #>> '{payment,supplier_id}' IS DISTINCT FROM v_payment.supplier_id
                   OR NEW.evidence_json::jsonb #>> '{payment,supplier_code_snapshot}' IS DISTINCT FROM v_payment.supplier_code_snapshot
                   OR NEW.evidence_json::jsonb #>> '{payment,supplier_name_snapshot}' IS DISTINCT FROM v_payment.supplier_name_snapshot
                   OR NEW.evidence_json::jsonb #>> '{payment,payment_reference}' IS DISTINCT FROM v_payment.payment_reference
                   OR NEW.evidence_json::jsonb #>> '{payment,payment_date}' IS DISTINCT FROM v_payment.payment_date::text
                   OR (NEW.evidence_json::jsonb #>> '{payment,amount}')::numeric IS DISTINCT FROM v_payment.amount
                   OR NEW.evidence_json::jsonb #>> '{payment,currency_code}' IS DISTINCT FROM v_payment.currency_code
                   OR NEW.evidence_json::jsonb #>> '{bank,bank_transaction_id}' IS DISTINCT FROM v_transaction.id
                   OR NEW.evidence_json::jsonb #>> '{bank,treasury_bank_account_id}' IS DISTINCT FROM v_transaction.treasury_bank_account_id
                   OR NEW.evidence_json::jsonb #>> '{bank,transaction_date}' IS DISTINCT FROM v_transaction.transaction_date::text
                   OR (NEW.evidence_json::jsonb #>> '{bank,amount}')::numeric IS DISTINCT FROM v_transaction.amount
                   OR NEW.evidence_json::jsonb #>> '{bank,currency_code}' IS DISTINCT FROM v_bank_account.currency_code
                   OR NEW.evidence_json::jsonb #>> '{bank,external_id}' IS DISTINCT FROM v_transaction.external_id
                   OR NEW.evidence_json::jsonb #>> '{bank,reference}' IS DISTINCT FROM v_transaction.reference
                   OR NEW.evidence_json::jsonb #>> '{bank,source_import_id}' IS DISTINCT FROM v_import.id
                   OR NEW.evidence_json::jsonb #>> '{bank,source_format_version}' IS DISTINCT FROM v_import.format_version
                   OR NEW.evidence_json::jsonb #>> '{bank,source_content_hash}' IS DISTINCT FROM v_import.content_hash
                   OR NEW.evidence_json::jsonb #>> '{bank,source_line_number}' IS DISTINCT FROM v_line.line_number::text
                   OR NEW.evidence_json::jsonb #>> '{bank,source_row_hash}' IS DISTINCT FROM v_line.row_hash
                   OR NEW.evidence_json::jsonb #>> '{match_basis}' IS DISTINCT FROM NEW.matching_basis THEN
                    RAISE EXCEPTION 'Supplier reconciliation evidence snapshot does not match immutable source records'
                        USING ERRCODE = '23514';
                END IF;

                SELECT EXISTS (
                    SELECT 1
                      FROM supplier_payment_bank_reconciliation_events AS active_event
                     WHERE active_event.organization_id = NEW.organization_id
                       AND active_event.supplier_payment_id = NEW.supplier_payment_id
                       AND active_event.bank_transaction_id <> NEW.bank_transaction_id
                       AND active_event.event_sequence = (
                           SELECT MAX(latest.event_sequence)
                             FROM supplier_payment_bank_reconciliation_events AS latest
                            WHERE latest.organization_id = active_event.organization_id
                              AND latest.bank_transaction_id = active_event.bank_transaction_id
                       )
                       AND active_event.event_type IN ('PROPOSED', 'CONFIRMED')
                ) INTO v_payment_already_active;
                IF v_payment_already_active THEN
                    RAISE EXCEPTION 'Supplier payment already has an active bank reconciliation'
                        USING ERRCODE = '23514';
                END IF;

                SELECT EXISTS (
                    SELECT 1
                      FROM bank_reconciliation_events AS active_event
                     WHERE active_event.organization_id = NEW.organization_id
                       AND active_event.bank_transaction_id = NEW.bank_transaction_id
                       AND active_event.event_sequence = (
                           SELECT MAX(latest.event_sequence)
                             FROM bank_reconciliation_events AS latest
                            WHERE latest.organization_id = active_event.organization_id
                              AND latest.bank_transaction_id = active_event.bank_transaction_id
                       )
                       AND active_event.event_type IN ('PROPOSED', 'CONFIRMED')
                ) INTO v_customer_match_active;
                IF v_customer_match_active THEN
                    RAISE EXCEPTION 'Bank movement already has an active customer reconciliation'
                        USING ERRCODE = '23514';
                END IF;

            ELSIF NEW.event_type = 'CONFIRMED' THEN
                IF NOT v_has_last
                   OR v_last.event_type <> 'PROPOSED'
                   OR v_last.supplier_payment_id IS DISTINCT FROM NEW.supplier_payment_id THEN
                    RAISE EXCEPTION 'Only the latest matching supplier proposal can be confirmed'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id = v_last.actor_id THEN
                    RAISE EXCEPTION 'Supplier proposal creator cannot confirm the same reconciliation'
                        USING ERRCODE = '23514';
                END IF;

            ELSIF NEW.event_type = 'REJECTED' THEN
                IF NOT v_has_last
                   OR v_last.event_type <> 'PROPOSED'
                   OR v_last.supplier_payment_id IS DISTINCT FROM NEW.supplier_payment_id THEN
                    RAISE EXCEPTION 'Only the latest matching supplier proposal can be rejected'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id = v_last.actor_id THEN
                    RAISE EXCEPTION 'Supplier proposal creator cannot reject the same reconciliation'
                        USING ERRCODE = '23514';
                END IF;

            ELSIF NEW.event_type = 'REVERSED' THEN
                IF NOT v_has_last
                   OR v_last.event_type <> 'CONFIRMED'
                   OR v_last.supplier_payment_id IS DISTINCT FROM NEW.supplier_payment_id THEN
                    RAISE EXCEPTION 'Only the latest confirmed supplier reconciliation can be reversed'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id = v_last.actor_id THEN
                    RAISE EXCEPTION 'Supplier reconciliation confirmer cannot reverse the same reconciliation'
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
        CREATE TRIGGER trg_supplier_payment_bank_reconciliation_event_guard
        BEFORE INSERT ON supplier_payment_bank_reconciliation_events
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_payment_bank_reconciliation_event();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_bank_reconciliation_events_append_only
        BEFORE UPDATE OR DELETE ON supplier_payment_bank_reconciliation_events
        FOR EACH ROW EXECUTE FUNCTION reject_supplier_payment_mutation();
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_payment_reversal_reconciliation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_payment_id text;
            v_active boolean;
        BEGIN
            SELECT id INTO v_payment_id
              FROM supplier_payments
             WHERE organization_id = NEW.organization_id
               AND id = NEW.payment_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier payment not found'
                    USING ERRCODE = '23503';
            END IF;

            SELECT EXISTS (
                SELECT 1
                  FROM supplier_payment_bank_reconciliation_events AS active_event
                 WHERE active_event.organization_id = NEW.organization_id
                   AND active_event.supplier_payment_id = NEW.payment_id
                   AND active_event.event_sequence = (
                       SELECT MAX(latest.event_sequence)
                         FROM supplier_payment_bank_reconciliation_events AS latest
                        WHERE latest.organization_id = active_event.organization_id
                          AND latest.bank_transaction_id = active_event.bank_transaction_id
                   )
                   AND active_event.event_type IN ('PROPOSED', 'CONFIRMED')
            ) INTO v_active;
            IF v_active THEN
                RAISE EXCEPTION 'Reverse the active supplier bank reconciliation before reversing the payment'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_supplier_payment_reversal_reconciliation_guard
        BEFORE INSERT ON supplier_payment_reversals
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_payment_reversal_reconciliation();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payment_reversal_reconciliation_guard ON supplier_payment_reversals")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_supplier_payment_reversal_reconciliation()")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payment_bank_reconciliation_events_append_only ON supplier_payment_bank_reconciliation_events")
    op.execute("DROP TRIGGER IF EXISTS trg_supplier_payment_bank_reconciliation_event_guard ON supplier_payment_bank_reconciliation_events")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_supplier_payment_bank_reconciliation_event()")
    op.drop_index(
        "ix_supplier_payment_bank_rec_events_org_transaction_sequence",
        table_name="supplier_payment_bank_reconciliation_events",
    )
    op.drop_index(
        "ix_supplier_payment_bank_rec_events_org_payment_sequence",
        table_name="supplier_payment_bank_reconciliation_events",
    )
    op.drop_table("supplier_payment_bank_reconciliation_events")
