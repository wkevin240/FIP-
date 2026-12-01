"""Add immutable period-close runs and independent snapshot sign-off.

Revision ID: 20261201_0049
Revises: 20261201_0048
"""

from typing import Sequence, Union

from alembic import op

from app.db.migration_runtime_role import configured_runtime_role_sql
import sqlalchemy as sa


revision: str = "20261201_0049"
down_revision: Union[str, None] = "20261201_0048"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "fiscal_period_close_runs",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("fiscal_period_id", sa.String(), nullable=False),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("checklist_version", sa.String(length=64), nullable=False),
        sa.Column("snapshot_json", sa.Text(), nullable=False),
        sa.Column("snapshot_sha256", sa.String(length=64), nullable=False),
        sa.Column("created_by_user_id", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "id", name="uq_fiscal_period_close_runs_organization_id"),
        sa.UniqueConstraint(
            "organization_id", "fiscal_period_id", "request_id",
            name="uq_fiscal_period_close_runs_request",
        ),
        sa.CheckConstraint("length(request_id) = 36", name="ck_fiscal_period_close_runs_request_id_length"),
        sa.CheckConstraint("length(checklist_version) > 0", name="ck_fiscal_period_close_runs_checklist_version"),
        sa.CheckConstraint("length(snapshot_sha256) = 64", name="ck_fiscal_period_close_runs_snapshot_hash_length"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], name="fk_fiscal_period_close_runs_organization", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["fiscal_period_id"], ["fiscal_periods.id"], name="fk_fiscal_period_close_runs_period", ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], name="fk_fiscal_period_close_runs_creator", ondelete="RESTRICT"),
    )
    op.create_index(
        "ix_fiscal_period_close_runs_org_period_created",
        "fiscal_period_close_runs",
        ["organization_id", "fiscal_period_id", "created_at"],
    )

    op.create_table(
        "fiscal_period_close_run_events",
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("close_run_id", sa.String(), nullable=False),
        sa.Column("sequence_number", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("event_type", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.String(), nullable=False),
        sa.Column("acknowledge_review_items", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "organization_id", "close_run_id", "sequence_number",
            name="uq_fiscal_period_close_run_event_sequence",
        ),
        sa.UniqueConstraint(
            "organization_id", "close_run_id", "request_id", "event_type",
            name="uq_fiscal_period_close_run_event_request",
        ),
        sa.CheckConstraint("sequence_number > 0", name="ck_fiscal_period_close_run_event_sequence_positive"),
        sa.CheckConstraint(
            "event_type IN ('CREATED', 'APPROVED', 'REJECTED', 'STALE')",
            name="ck_fiscal_period_close_run_event_type",
        ),
        sa.CheckConstraint("length(request_id) = 36", name="ck_fiscal_period_close_run_event_request_id_length"),
        sa.CheckConstraint("length(trim(reason)) > 0", name="ck_fiscal_period_close_run_event_reason_not_blank"),
        sa.ForeignKeyConstraint(
            ["organization_id", "close_run_id"],
            ["fiscal_period_close_runs.organization_id", "fiscal_period_close_runs.id"],
            name="fk_fiscal_period_close_run_event_run",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], name="fk_fiscal_period_close_run_event_actor", ondelete="RESTRICT"),
    )
    op.create_index(
        "ix_fiscal_period_close_run_events_org_run_sequence",
        "fiscal_period_close_run_events",
        ["organization_id", "close_run_id", "sequence_number"],
    )

    op.execute("""
        CREATE OR REPLACE FUNCTION fip_reject_fiscal_period_close_run_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is immutable', TG_TABLE_NAME USING ERRCODE = '55000';
            RETURN NULL;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_fiscal_period_close_runs_immutable
        BEFORE UPDATE OR DELETE ON fiscal_period_close_runs
        FOR EACH ROW EXECUTE FUNCTION fip_reject_fiscal_period_close_run_mutation();
    """)
    op.execute("""
        CREATE TRIGGER trg_fiscal_period_close_runs_no_truncate
        BEFORE TRUNCATE ON fiscal_period_close_runs
        FOR EACH STATEMENT EXECUTE FUNCTION fip_reject_fiscal_period_close_run_mutation();
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION fip_guard_fiscal_period_close_run_event()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            v_period_id text;
            v_created_by text;
            v_snapshot_json text;
            v_period_status text;
            v_last_sequence integer;
            v_last_event_type text;
            v_actor_active boolean;
            v_actor_superuser boolean;
            v_membership_active boolean;
            v_membership_role text;
            v_run_request_id text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'Fiscal period close run events are append-only'
                    USING ERRCODE = '55000';
            END IF;

            SELECT fiscal_period_id, created_by_user_id, snapshot_json, request_id
              INTO v_period_id, v_created_by, v_snapshot_json, v_run_request_id
              FROM fiscal_period_close_runs
             WHERE organization_id = NEW.organization_id AND id = NEW.close_run_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Fiscal period close run not found' USING ERRCODE = '23503';
            END IF;

            SELECT status::text INTO v_period_status
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id AND id = v_period_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Fiscal period close run period not found' USING ERRCODE = '23503';
            END IF;

            PERFORM 1
              FROM fiscal_period_close_runs
             WHERE organization_id = NEW.organization_id AND id = NEW.close_run_id
             FOR UPDATE;

            SELECT sequence_number, event_type
              INTO v_last_sequence, v_last_event_type
              FROM fiscal_period_close_run_events
             WHERE organization_id = NEW.organization_id AND close_run_id = NEW.close_run_id
             ORDER BY sequence_number DESC LIMIT 1;

            IF NEW.sequence_number <> coalesce(v_last_sequence, 0) + 1 THEN
                RAISE EXCEPTION 'Fiscal period close run event sequence is not contiguous'
                    USING ERRCODE = '23514';
            END IF;

            SELECT is_active, is_superuser INTO v_actor_active, v_actor_superuser
              FROM users WHERE id = NEW.actor_id FOR SHARE;
            IF NOT FOUND OR NOT v_actor_active THEN
                RAISE EXCEPTION 'Close-run actor must be an active user' USING ERRCODE = '23514';
            END IF;

            SELECT is_active, role::text INTO v_membership_active, v_membership_role
              FROM organization_memberships
             WHERE organization_id = NEW.organization_id AND user_id = NEW.actor_id
             FOR SHARE;
            IF NOT FOUND OR NOT v_membership_active THEN
                RAISE EXCEPTION 'Close-run actor must be an active organization member'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.event_type = 'CREATED' THEN
                IF NEW.sequence_number <> 1
                   OR NEW.actor_id <> v_created_by
                   OR NEW.request_id <> v_run_request_id
                   OR v_period_status <> 'OPEN' THEN
                    RAISE EXCEPTION 'Invalid close-run creation event' USING ERRCODE = '23514';
                END IF;
                IF NOT coalesce(v_actor_superuser, false)
                   AND v_membership_role NOT IN ('ACCOUNTANT', 'OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Close-run creator role is not permitted' USING ERRCODE = '23514';
                END IF;
            ELSE
                IF NEW.sequence_number <> 2
                   OR v_last_sequence <> 1
                   OR v_last_event_type <> 'CREATED'
                   OR NEW.actor_id = v_created_by THEN
                    RAISE EXCEPTION 'Close-run decision requires an independent reviewer'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT coalesce(v_actor_superuser, false)
                   AND v_membership_role NOT IN ('MANAGER', 'OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Close-run reviewer role is not permitted' USING ERRCODE = '23514';
                END IF;
                IF NEW.event_type = 'APPROVED' THEN
                    IF v_period_status <> 'OPEN' THEN
                        RAISE EXCEPTION 'Only an open fiscal period can receive close-run approval'
                            USING ERRCODE = '23514';
                    END IF;
                    IF (v_snapshot_json::jsonb ->> 'ledger_gate_passed') IS DISTINCT FROM 'true' THEN
                        RAISE EXCEPTION 'Close-run approval requires a passed general-ledger gate'
                            USING ERRCODE = '23514';
                    END IF;
                    IF (v_snapshot_json::jsonb ->> 'review_required') = 'true'
                       AND NOT NEW.acknowledge_review_items THEN
                        RAISE EXCEPTION 'Close-run review exceptions require explicit acknowledgement'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_fiscal_period_close_run_events_guard
        BEFORE INSERT ON fiscal_period_close_run_events
        FOR EACH ROW EXECUTE FUNCTION fip_guard_fiscal_period_close_run_event();
    """)
    op.execute("""
        CREATE TRIGGER trg_fiscal_period_close_run_events_immutable
        BEFORE UPDATE OR DELETE ON fiscal_period_close_run_events
        FOR EACH ROW EXECUTE FUNCTION fip_reject_fiscal_period_close_run_mutation();
    """)
    op.execute("""
        CREATE TRIGGER trg_fiscal_period_close_run_events_no_truncate
        BEFORE TRUNCATE ON fiscal_period_close_run_events
        FOR EACH STATEMENT EXECUTE FUNCTION fip_reject_fiscal_period_close_run_mutation();
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION fip_create_fiscal_period_close_run_event()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            INSERT INTO fiscal_period_close_run_events (
                id, created_at, updated_at, organization_id, close_run_id,
                sequence_number, request_id, event_type, reason, actor_id,
                acknowledge_review_items
            ) VALUES (
                NEW.id || '-created', now(), now(), NEW.organization_id, NEW.id,
                1, NEW.request_id, 'CREATED', 'Close checklist snapshot captured',
                NEW.created_by_user_id, false
            );
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_fiscal_period_close_run_created_event
        AFTER INSERT ON fiscal_period_close_runs
        FOR EACH ROW EXECUTE FUNCTION fip_create_fiscal_period_close_run_event();
    """)
    _, runtime_role_identifier, _ = configured_runtime_role_sql()
    op.execute(f"""
        GRANT SELECT, INSERT ON fiscal_period_close_runs,
            fiscal_period_close_run_events TO {runtime_role_identifier}
    """)
    op.execute(f"""
        REVOKE UPDATE, DELETE, TRUNCATE ON fiscal_period_close_runs,
            fiscal_period_close_run_events FROM {runtime_role_identifier}
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_fiscal_period_close_run_created_event ON fiscal_period_close_runs")
    op.execute("DROP TRIGGER IF EXISTS trg_fiscal_period_close_run_events_no_truncate ON fiscal_period_close_run_events")
    op.execute("DROP TRIGGER IF EXISTS trg_fiscal_period_close_run_events_immutable ON fiscal_period_close_run_events")
    op.execute("DROP TRIGGER IF EXISTS trg_fiscal_period_close_run_events_guard ON fiscal_period_close_run_events")
    op.execute("DROP TRIGGER IF EXISTS trg_fiscal_period_close_runs_no_truncate ON fiscal_period_close_runs")
    op.execute("DROP TRIGGER IF EXISTS trg_fiscal_period_close_runs_immutable ON fiscal_period_close_runs")
    op.execute("DROP FUNCTION IF EXISTS fip_create_fiscal_period_close_run_event()")
    op.execute("DROP FUNCTION IF EXISTS fip_guard_fiscal_period_close_run_event()")
    op.execute("DROP FUNCTION IF EXISTS fip_reject_fiscal_period_close_run_mutation()")
    op.drop_table("fiscal_period_close_run_events")
    op.drop_index("ix_fiscal_period_close_runs_org_period_created", table_name="fiscal_period_close_runs")
    op.drop_table("fiscal_period_close_runs")
