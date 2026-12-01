"""Add maker-checker approval for posted journal reversals.

Revision ID: 20261201_0048
Revises: 20261201_0047
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261201_0048"
down_revision: Union[str, None] = "20261201_0047"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "journal_entry_reversal_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("journal_entry_id", sa.String(), nullable=False),
        sa.Column("sequence_number", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=24), nullable=False),
        sa.Column("reason", sa.String(length=1000), nullable=False),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id",
            "journal_entry_id",
            "sequence_number",
            name="uq_journal_reversal_event_sequence",
        ),
        sa.UniqueConstraint(
            "organization_id",
            "journal_entry_id",
            "request_id",
            "event_type",
            name="uq_journal_reversal_event_request_type",
        ),
        sa.CheckConstraint(
            "sequence_number > 0",
            name="ck_journal_reversal_event_sequence_positive",
        ),
        sa.CheckConstraint(
            "event_type IN ('REVERSAL_REQUESTED', 'REVERSAL_APPROVED', 'REVERSAL_REJECTED')",
            name="ck_journal_reversal_event_type",
        ),
        sa.CheckConstraint(
            "length(btrim(request_id)) > 0",
            name="ck_journal_reversal_event_request_not_blank",
        ),
        sa.CheckConstraint(
            "length(btrim(reason)) > 0",
            name="ck_journal_reversal_event_reason_not_blank",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "journal_entry_id"],
            ["journal_entries.organization_id", "journal_entries.id"],
            name="fk_journal_reversal_event_source",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name="fk_journal_reversal_event_actor",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_journal_reversal_events_org_journal_sequence",
        "journal_entry_reversal_events",
        ["organization_id", "journal_entry_id", "sequence_number"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_journal_entry_reversal_event()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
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
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_journal_entry_reversal_event_guard
        BEFORE INSERT OR UPDATE OR DELETE ON journal_entry_reversal_events
        FOR EACH ROW EXECUTE FUNCTION fip_guard_journal_entry_reversal_event();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_reject_journal_reversal_event_truncate()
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
    op.execute(
        """
        CREATE TRIGGER trg_journal_reversal_event_no_truncate
        BEFORE TRUNCATE ON journal_entry_reversal_events
        FOR EACH STATEMENT EXECUTE FUNCTION fip_reject_journal_reversal_event_truncate();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_journal_entry_reversal_execution()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_event_type text;
            v_event_actor text;
            v_original_period_id text;
            v_original_status text;
            v_reversal_status text;
            v_reversal_creator text;
            v_reversal_poster text;
        BEGIN
            IF TG_OP = 'UPDATE'
               AND NEW.reversal_of_id IS DISTINCT FROM OLD.reversal_of_id THEN
                RAISE EXCEPTION 'A journal reversal source link is immutable'
                    USING ERRCODE = '55000';
            END IF;

            IF TG_OP = 'INSERT' AND NEW.reversal_of_id IS NOT NULL THEN
                SELECT fiscal_period_id
                  INTO v_original_period_id
                  FROM journal_entries
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.reversal_of_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Original journal entry for reversal was not found'
                        USING ERRCODE = '23503';
                END IF;

                PERFORM 1
                  FROM fiscal_periods
                 WHERE organization_id = NEW.organization_id
                   AND id = v_original_period_id
                 FOR UPDATE;
                IF NOT FOUND OR NEW.fiscal_period_id IS DISTINCT FROM v_original_period_id THEN
                    RAISE EXCEPTION 'A reversal journal must remain in the original fiscal period'
                        USING ERRCODE = '23514';
                END IF;

                SELECT status::text
                  INTO v_original_status
                  FROM journal_entries
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.reversal_of_id
                 FOR UPDATE;
                IF NOT FOUND OR v_original_status <> 'POSTED' OR NEW.status::text <> 'DRAFT' THEN
                    RAISE EXCEPTION 'A reversal journal can only be created for a currently POSTED source'
                        USING ERRCODE = '23514';
                END IF;

                SELECT event_type, actor_id
                  INTO v_event_type, v_event_actor
                  FROM journal_entry_reversal_events
                 WHERE organization_id = NEW.organization_id
                   AND journal_entry_id = NEW.reversal_of_id
                 ORDER BY sequence_number DESC
                 LIMIT 1;
                IF v_event_type IS DISTINCT FROM 'REVERSAL_APPROVED'
                   OR v_event_actor IS DISTINCT FROM NEW.created_by THEN
                    RAISE EXCEPTION 'A reversal journal requires an approved request by its creator'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF TG_OP = 'UPDATE'
               AND OLD.reversal_of_id IS NOT NULL
               AND OLD.status::text = 'DRAFT'
               AND NEW.status::text = 'POSTED' THEN
                PERFORM 1
                  FROM fiscal_periods
                 WHERE organization_id = NEW.organization_id
                   AND id = NEW.fiscal_period_id
                 FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Reversal journal fiscal period was not found'
                        USING ERRCODE = '23503';
                END IF;

                SELECT event_type, actor_id
                  INTO v_event_type, v_event_actor
                  FROM journal_entry_reversal_events
                 WHERE organization_id = NEW.organization_id
                   AND journal_entry_id = NEW.reversal_of_id
                 ORDER BY sequence_number DESC
                 LIMIT 1;
                IF v_event_type IS DISTINCT FROM 'REVERSAL_APPROVED'
                   OR v_event_actor IS DISTINCT FROM NEW.created_by
                   OR NEW.posted_by IS DISTINCT FROM v_event_actor THEN
                    RAISE EXCEPTION 'Only the approved reversal decision maker may post its reversal journal'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF TG_OP = 'UPDATE'
               AND OLD.reversal_of_id IS NULL
               AND OLD.status::text = 'POSTED'
               AND NEW.status::text = 'REVERSED' THEN
                PERFORM 1
                  FROM fiscal_periods
                 WHERE organization_id = OLD.organization_id
                   AND id = OLD.fiscal_period_id
                 FOR UPDATE;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Original journal fiscal period was not found'
                        USING ERRCODE = '23503';
                END IF;

                SELECT event_type, actor_id
                  INTO v_event_type, v_event_actor
                  FROM journal_entry_reversal_events
                 WHERE organization_id = OLD.organization_id
                   AND journal_entry_id = OLD.id
                 ORDER BY sequence_number DESC
                 LIMIT 1;
                SELECT status::text, created_by, posted_by
                  INTO v_reversal_status, v_reversal_creator, v_reversal_poster
                  FROM journal_entries
                 WHERE organization_id = OLD.organization_id
                   AND reversal_of_id = OLD.id;
                IF v_event_type IS DISTINCT FROM 'REVERSAL_APPROVED'
                   OR NOT FOUND
                   OR v_reversal_status IS DISTINCT FROM 'POSTED'
                   OR v_reversal_creator IS DISTINCT FROM v_event_actor
                   OR v_reversal_poster IS DISTINCT FROM v_event_actor THEN
                    RAISE EXCEPTION 'A posted journal can be marked REVERSED only by its approved reversal workflow'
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
        CREATE TRIGGER trg_journal_entry_reversal_execution_guard
        BEFORE INSERT OR UPDATE ON journal_entries
        FOR EACH ROW EXECUTE FUNCTION fip_guard_journal_entry_reversal_execution();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM journal_entry_reversal_events) THEN
                RAISE EXCEPTION 'Cannot downgrade while journal reversal approval events exist'
                    USING ERRCODE = '55000';
            END IF;
            IF EXISTS (SELECT 1 FROM journal_entries WHERE reversal_of_id IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade while reversal journals exist'
                    USING ERRCODE = '55000';
            END IF;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_journal_entry_reversal_execution_guard ON journal_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_journal_reversal_event_no_truncate ON journal_entry_reversal_events")
    op.execute("DROP TRIGGER IF EXISTS trg_journal_entry_reversal_event_guard ON journal_entry_reversal_events")
    op.execute("DROP FUNCTION IF EXISTS fip_reject_journal_reversal_event_truncate()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_journal_entry_reversal_execution()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_journal_entry_reversal_event()")
    op.drop_table("journal_entry_reversal_events")
