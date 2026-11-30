"""Add maker-checker void lifecycle and replacement versions for AP journal drafts.

Revision ID: 20261130_0045
Revises: 20261130_0044
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261130_0045"
down_revision: Union[str, None] = "20261130_0044"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # A supplier invoice may have multiple historical draft links, but only
    # after each previous version has a final VOID_APPROVED event. The database
    # trigger below serializes this check on the invoice row.
    op.drop_constraint(
        "uq_supplier_invoice_journal_drafts_org_invoice",
        "supplier_invoice_journal_drafts",
        type_="unique",
    )
    op.drop_constraint(
        "uq_supplier_invoice_journal_drafts_org_coding",
        "supplier_invoice_journal_drafts",
        type_="unique",
    )

    op.create_table(
        "supplier_invoice_journal_draft_void_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("draft_id", sa.String(), nullable=False),
        sa.Column("sequence_number", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=1000), nullable=False),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "draft_id", "sequence_number",
            name="uq_ap_invoice_journal_draft_void_event_sequence",
        ),
        sa.UniqueConstraint(
            "organization_id", "draft_id", "request_id", "event_type",
            name="uq_ap_invoice_journal_draft_void_event_request_type",
        ),
        sa.CheckConstraint(
            "sequence_number > 0",
            name="ck_ap_invoice_journal_draft_void_event_sequence_positive",
        ),
        sa.CheckConstraint(
            "event_type IN ('VOID_REQUESTED', 'VOID_APPROVED', 'VOID_REJECTED')",
            name="ck_ap_invoice_journal_draft_void_event_type",
        ),
        sa.CheckConstraint(
            "length(btrim(request_id)) > 0",
            name="ck_ap_invoice_journal_draft_void_event_request_not_blank",
        ),
        sa.CheckConstraint(
            "length(btrim(reason)) > 0",
            name="ck_ap_invoice_journal_draft_void_event_reason_not_blank",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "draft_id"],
            ["supplier_invoice_journal_drafts.organization_id", "supplier_invoice_journal_drafts.id"],
            name="fk_ap_invoice_journal_draft_void_event_draft",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["users.id"],
            name="fk_ap_invoice_journal_draft_void_event_actor",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_ap_invoice_journal_draft_void_events_org_draft_sequence",
        "supplier_invoice_journal_draft_void_events",
        ["organization_id", "draft_id", "sequence_number"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_ap_invoice_draft_replacement()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_invoice_id text;
        BEGIN
            SELECT id INTO v_invoice_id
              FROM supplier_invoices
             WHERE organization_id = NEW.organization_id
               AND id = NEW.invoice_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier invoice for journal draft replacement does not exist'
                    USING ERRCODE = '23503';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM supplier_invoice_journal_drafts d
                  LEFT JOIN LATERAL (
                      SELECT e.event_type
                        FROM supplier_invoice_journal_draft_void_events e
                       WHERE e.organization_id = d.organization_id
                         AND e.draft_id = d.id
                       ORDER BY e.sequence_number DESC
                       LIMIT 1
                  ) latest ON true
                 WHERE d.organization_id = NEW.organization_id
                   AND d.invoice_id = NEW.invoice_id
                   AND coalesce(latest.event_type, '') <> 'VOID_APPROVED'
            ) THEN
                RAISE EXCEPTION 'A supplier invoice can have only one active journal draft version'
                    USING ERRCODE = '23505';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ap_invoice_draft_replacement_guard
        BEFORE INSERT ON supplier_invoice_journal_drafts
        FOR EACH ROW EXECUTE FUNCTION fip_guard_ap_invoice_draft_replacement();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_ap_invoice_journal_draft_void_event()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_journal_entry_id text;
            v_invoice_id text;
            v_draft_creator text;
            v_journal_status text;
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
                RAISE EXCEPTION 'Supplier-invoice journal draft void events are append-only'
                    USING ERRCODE = '55000';
            END IF;

            -- Global lock order for this lifecycle is journal -> invoice -> link.
            -- Posting already owns the journal row lock, so the event insert waits
            -- for it (or posting waits for the event) without a check/commit race.
            SELECT journal_entry_id, invoice_id
              INTO v_journal_entry_id, v_invoice_id
              FROM supplier_invoice_journal_drafts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.draft_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier-invoice journal draft not found'
                    USING ERRCODE = '23503';
            END IF;

            SELECT status::text INTO v_journal_status
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = v_journal_entry_id
             FOR UPDATE;
            IF NOT FOUND OR v_journal_status <> 'DRAFT' THEN
                RAISE EXCEPTION 'Only an unposted DRAFT journal can enter the void lifecycle'
                    USING ERRCODE = '23514';
            END IF;

            PERFORM 1
              FROM supplier_invoices
             WHERE organization_id = NEW.organization_id
               AND id = v_invoice_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier invoice not found for journal draft void'
                    USING ERRCODE = '23503';
            END IF;

            SELECT created_by INTO v_draft_creator
              FROM supplier_invoice_journal_drafts
             WHERE organization_id = NEW.organization_id
               AND id = NEW.draft_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Supplier-invoice journal draft not found'
                    USING ERRCODE = '23503';
            END IF;

            SELECT sequence_number, event_type, request_id, actor_id
              INTO v_last_sequence, v_last_event_type, v_last_request_id, v_last_actor_id
              FROM supplier_invoice_journal_draft_void_events
             WHERE organization_id = NEW.organization_id
               AND draft_id = NEW.draft_id
             ORDER BY sequence_number DESC
             LIMIT 1;

            IF NEW.sequence_number <> coalesce(v_last_sequence, 0) + 1 THEN
                RAISE EXCEPTION 'Void lifecycle event sequence is not contiguous'
                    USING ERRCODE = '23514';
            END IF;
            IF length(btrim(NEW.reason)) = 0 OR length(btrim(NEW.request_id)) = 0 THEN
                RAISE EXCEPTION 'Void lifecycle events require a request identifier and reason'
                    USING ERRCODE = '23514';
            END IF;

            SELECT is_active, is_superuser
              INTO v_actor_active, v_actor_superuser
              FROM users
             WHERE id = NEW.actor_id
             FOR SHARE;
            IF NOT FOUND OR NOT v_actor_active THEN
                RAISE EXCEPTION 'Void lifecycle actor must be an active user'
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
                    RAISE EXCEPTION 'Void lifecycle actor must be an active organization member'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            IF NEW.event_type = 'VOID_REQUESTED' THEN
                IF v_last_event_type IS NOT NULL AND v_last_event_type <> 'VOID_REJECTED' THEN
                    RAISE EXCEPTION 'A void request is already pending or finalized'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id = v_draft_creator THEN
                    RAISE EXCEPTION 'Journal draft creator cannot request its own void'
                        USING ERRCODE = '23514';
                END IF;
                IF v_last_request_id IS NOT NULL AND NEW.request_id = v_last_request_id THEN
                    RAISE EXCEPTION 'A new void request must use a new request identifier'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT coalesce(v_actor_superuser, false)
                   AND v_membership_role NOT IN ('ACCOUNTANT', 'OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Only an accountant or administrator may request a journal draft void'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.event_type IN ('VOID_APPROVED', 'VOID_REJECTED') THEN
                IF v_last_event_type <> 'VOID_REQUESTED'
                   OR NEW.request_id IS DISTINCT FROM v_last_request_id THEN
                    RAISE EXCEPTION 'A void decision must resolve the current request'
                        USING ERRCODE = '23514';
                END IF;
                IF NEW.actor_id IN (v_draft_creator, v_last_actor_id) THEN
                    RAISE EXCEPTION 'Void decision maker must differ from the draft creator and requester'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT coalesce(v_actor_superuser, false)
                   AND v_membership_role NOT IN ('MANAGER', 'OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Only a manager or administrator may decide a journal draft void'
                        USING ERRCODE = '23514';
                END IF;
            ELSE
                RAISE EXCEPTION 'Unsupported supplier-invoice journal draft void event'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ap_invoice_journal_draft_void_event_guard
        BEFORE INSERT OR UPDATE OR DELETE ON supplier_invoice_journal_draft_void_events
        FOR EACH ROW EXECUTE FUNCTION fip_guard_ap_invoice_journal_draft_void_event();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_ap_invoice_journal_void_post()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_draft_id text;
            v_last_event_type text;
        BEGIN
            IF TG_OP = 'UPDATE'
               AND OLD.status::text = 'DRAFT'
               AND NEW.status::text = 'POSTED' THEN
                SELECT id INTO v_draft_id
                  FROM supplier_invoice_journal_drafts
                 WHERE organization_id = NEW.organization_id
                   AND journal_entry_id = NEW.id;
                IF FOUND THEN
                    SELECT event_type INTO v_last_event_type
                      FROM supplier_invoice_journal_draft_void_events
                     WHERE organization_id = NEW.organization_id
                       AND draft_id = v_draft_id
                     ORDER BY sequence_number DESC
                     LIMIT 1;
                    IF v_last_event_type IN ('VOID_REQUESTED', 'VOID_APPROVED') THEN
                        RAISE EXCEPTION 'A journal draft with a pending or approved void cannot be posted'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ap_invoice_journal_void_post_guard
        BEFORE UPDATE OF status ON journal_entries
        FOR EACH ROW EXECUTE FUNCTION fip_guard_ap_invoice_journal_void_post();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_ap_invoice_journal_void_post_guard ON journal_entries")
    op.execute("DROP TRIGGER IF EXISTS trg_ap_invoice_journal_draft_void_event_guard ON supplier_invoice_journal_draft_void_events")
    op.execute("DROP TRIGGER IF EXISTS trg_ap_invoice_draft_replacement_guard ON supplier_invoice_journal_drafts")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_ap_invoice_journal_void_post()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_ap_invoice_journal_draft_void_event()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_ap_invoice_draft_replacement()")
    op.drop_index(
        "ix_ap_invoice_journal_draft_void_events_org_draft_sequence",
        table_name="supplier_invoice_journal_draft_void_events",
    )
    op.drop_table("supplier_invoice_journal_draft_void_events")

    # This downgrade is intentionally non-destructive: it fails rather than
    # discard the version history if multiple drafts exist for one invoice/coding.
    op.create_unique_constraint(
        "uq_supplier_invoice_journal_drafts_org_invoice",
        "supplier_invoice_journal_drafts",
        ["organization_id", "invoice_id"],
    )
    op.create_unique_constraint(
        "uq_supplier_invoice_journal_drafts_org_coding",
        "supplier_invoice_journal_drafts",
        ["organization_id", "coding_id"],
    )
