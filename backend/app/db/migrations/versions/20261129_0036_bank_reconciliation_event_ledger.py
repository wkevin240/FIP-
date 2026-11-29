"""Add append-only bank-to-customer-receipt reconciliation events.

Revision ID: 20261129_0036
Revises: 20261129_0035
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261129_0036"
down_revision: Union[str, None] = "20261129_0035"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "bank_reconciliation_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("bank_transaction_id", sa.String(), nullable=False),
        sa.Column("receipt_id", sa.String(), nullable=False),
        sa.Column("event_sequence", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("previous_event_id", sa.String(), nullable=True),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("matching_basis", sa.String(length=32), nullable=True),
        sa.Column("evidence_json", sa.Text(), nullable=True),
        sa.CheckConstraint("event_sequence > 0", name="ck_bank_reconciliation_events_sequence_positive"),
        sa.CheckConstraint(
            "event_type IN ('PROPOSED', 'CONFIRMED', 'REJECTED', 'REVERSED')",
            name="ck_bank_reconciliation_events_type",
        ),
        sa.CheckConstraint(
            "length(trim(idempotency_key)) > 0",
            name="ck_bank_reconciliation_events_idempotency_not_blank",
        ),
        sa.CheckConstraint(
            "(event_type = 'PROPOSED' AND matching_basis IN ('REFERENCE_AMOUNT_DATE', 'AMOUNT_DATE') "
            "AND evidence_json IS NOT NULL) OR "
            "(event_type <> 'PROPOSED' AND matching_basis IS NULL AND evidence_json IS NULL)",
            name="ck_bank_reconciliation_events_proposal_evidence",
        ),
        sa.CheckConstraint(
            "(event_type IN ('REJECTED', 'REVERSED') AND reason IS NOT NULL AND length(trim(reason)) > 0) "
            "OR (event_type IN ('PROPOSED', 'CONFIRMED') AND reason IS NULL)",
            name="ck_bank_reconciliation_events_reason",
        ),
        sa.CheckConstraint(
            "evidence_json IS NULL OR jsonb_typeof(evidence_json::jsonb) = 'object'",
            name="ck_bank_reconciliation_events_evidence_object",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_bank_reconciliation_events_organization",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "bank_transaction_id"],
            ["bank_transactions.organization_id", "bank_transactions.id"],
            name="fk_bank_reconciliation_events_bank_transaction",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "receipt_id"],
            ["customer_receipts.organization_id", "customer_receipts.id"],
            name="fk_bank_reconciliation_events_customer_receipt",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "bank_transaction_id", "previous_event_id"],
            [
                "bank_reconciliation_events.organization_id",
                "bank_reconciliation_events.bank_transaction_id",
                "bank_reconciliation_events.id",
            ],
            name="fk_bank_reconciliation_events_previous_event",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_bank_reconciliation_events_actor",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "id", name="uq_bank_reconciliation_events_org_id"),
        sa.UniqueConstraint(
            "organization_id",
            "bank_transaction_id",
            "id",
            name="uq_bank_reconciliation_events_org_transaction_id",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "bank_transaction_id",
            "event_sequence",
            name="uq_bank_reconciliation_events_org_transaction_sequence",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "bank_transaction_id",
            "actor_id",
            "idempotency_key",
            name="uq_bank_reconciliation_events_idempotency",
        ),
    )
    op.create_index(
        "ix_bank_reconciliation_events_org_receipt_type",
        "bank_reconciliation_events",
        ["organization_id", "receipt_id", "event_type", "event_sequence"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_reconciliation_event()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_transaction bank_transactions%ROWTYPE;
            v_receipt customer_receipts%ROWTYPE;
            v_bank_account treasury_bank_accounts%ROWTYPE;
            v_last bank_reconciliation_events%ROWTYPE;
            v_has_last boolean;
            v_user_active boolean;
            v_membership_active boolean;
            v_receipt_already_confirmed boolean;
        BEGIN
            SELECT * INTO v_transaction
              FROM bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = NEW.bank_transaction_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Reconciliation bank transaction is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_receipt
              FROM customer_receipts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.receipt_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Reconciliation receipt is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_bank_account
              FROM treasury_bank_accounts
             WHERE organization_id = NEW.organization_id
               AND id = v_transaction.treasury_bank_account_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Reconciliation bank account is not available in this tenant'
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
                RAISE EXCEPTION 'Reconciliation actor must be an active member of the same tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_last
              FROM bank_reconciliation_events
             WHERE organization_id = NEW.organization_id
               AND bank_transaction_id = NEW.bank_transaction_id
             ORDER BY event_sequence DESC
             LIMIT 1;
            v_has_last := FOUND;

            IF v_has_last THEN
                IF NEW.event_sequence <> v_last.event_sequence + 1
                   OR NEW.previous_event_id IS DISTINCT FROM v_last.id THEN
                    RAISE EXCEPTION 'Reconciliation event sequence or predecessor is invalid'
                        USING ERRCODE = '23514';
                END IF;
            ELSE
                IF NEW.event_sequence <> 1 OR NEW.previous_event_id IS NOT NULL THEN
                    RAISE EXCEPTION 'First reconciliation event must start at sequence one'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.event_type = 'PROPOSED' THEN
                IF v_has_last AND v_last.event_type NOT IN ('REJECTED', 'REVERSED') THEN
                    RAISE EXCEPTION 'Only a rejected or reversed reconciliation can be proposed again'
                        USING ERRCODE = '23514';
                END IF;
                IF v_transaction.amount <= 0
                   OR v_transaction.amount IS DISTINCT FROM v_receipt.amount
                   OR v_transaction.transaction_date IS DISTINCT FROM v_receipt.receipt_date
                   OR v_receipt.currency_code IS DISTINCT FROM v_bank_account.currency_code THEN
                    RAISE EXCEPTION 'A reconciliation proposal requires exact positive amount, date and currency'
                        USING ERRCODE = '23514';
                END IF;

            ELSIF NEW.event_type = 'CONFIRMED' THEN
                IF NOT v_has_last
                   OR v_last.event_type <> 'PROPOSED'
                   OR v_last.receipt_id IS DISTINCT FROM NEW.receipt_id THEN
                    RAISE EXCEPTION 'Only the latest matching proposal can be confirmed'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id = v_last.actor_id THEN
                    RAISE EXCEPTION 'The proposal creator cannot confirm the same reconciliation'
                        USING ERRCODE = '23514';
                END IF;

                SELECT EXISTS (
                    SELECT 1
                      FROM bank_reconciliation_events AS confirmed
                     WHERE confirmed.organization_id = NEW.organization_id
                       AND confirmed.receipt_id = NEW.receipt_id
                       AND confirmed.bank_transaction_id <> NEW.bank_transaction_id
                       AND confirmed.event_type = 'CONFIRMED'
                       AND NOT EXISTS (
                           SELECT 1
                             FROM bank_reconciliation_events AS later
                            WHERE later.organization_id = confirmed.organization_id
                              AND later.bank_transaction_id = confirmed.bank_transaction_id
                              AND later.event_sequence > confirmed.event_sequence
                       )
                ) INTO v_receipt_already_confirmed;
                IF v_receipt_already_confirmed THEN
                    RAISE EXCEPTION 'Customer receipt is already actively reconciled to another bank movement'
                        USING ERRCODE = '23514';
                END IF;

            ELSIF NEW.event_type = 'REJECTED' THEN
                IF NOT v_has_last
                   OR v_last.event_type <> 'PROPOSED'
                   OR v_last.receipt_id IS DISTINCT FROM NEW.receipt_id THEN
                    RAISE EXCEPTION 'Only the latest matching proposal can be rejected'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id = v_last.actor_id THEN
                    RAISE EXCEPTION 'The proposal creator cannot reject the same reconciliation'
                        USING ERRCODE = '23514';
                END IF;

            ELSIF NEW.event_type = 'REVERSED' THEN
                IF NOT v_has_last
                   OR v_last.event_type <> 'CONFIRMED'
                   OR v_last.receipt_id IS DISTINCT FROM NEW.receipt_id THEN
                    RAISE EXCEPTION 'Only the latest confirmed reconciliation can be reversed'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id = v_last.actor_id THEN
                    RAISE EXCEPTION 'The confirmer cannot reverse the same reconciliation'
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
        CREATE OR REPLACE FUNCTION fip_reject_bank_reconciliation_event_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'Bank reconciliation events are append-only'
                USING ERRCODE = '55000';
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_reconciliation_event_guard
        BEFORE INSERT ON bank_reconciliation_events
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_bank_reconciliation_event();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_reconciliation_event_immutable
        BEFORE UPDATE OR DELETE ON bank_reconciliation_events
        FOR EACH ROW
        EXECUTE FUNCTION fip_reject_bank_reconciliation_event_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_bank_reconciliation_event_no_truncate
        BEFORE TRUNCATE ON bank_reconciliation_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION fip_reject_bank_reconciliation_event_mutation();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bank_reconciliation_event_no_truncate ON bank_reconciliation_events"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bank_reconciliation_event_immutable ON bank_reconciliation_events"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bank_reconciliation_event_guard ON bank_reconciliation_events"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_reject_bank_reconciliation_event_mutation()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_bank_reconciliation_event()")
    op.drop_index(
        "ix_bank_reconciliation_events_org_receipt_type",
        table_name="bank_reconciliation_events",
    )
    op.drop_table("bank_reconciliation_events")
