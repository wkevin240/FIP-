"""Keep close-run evidence read/append-only under the runtime role.

Revision ID: 20261201_0058
Revises: 20261201_0057
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261201_0058"
down_revision: Union[str, None] = "20261201_0057"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_GUARD_FUNCTION = """
CREATE OR REPLACE FUNCTION fip_guard_fiscal_period_close_run_event_v2()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_period_id text;
    v_created_by text;
    v_snapshot_json text;
    v_period_status text;
    v_last_sequence integer;
    v_last_event_type text;
    v_last_request_id text;
    v_last_acknowledge_review_items boolean;
    v_actor_active boolean;
    v_actor_superuser boolean;
    v_membership_active boolean;
    v_membership_role text;
    v_run_request_id text;
    v_latest_run_id text;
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

    __RUN_ROW_LOCK__

    SELECT sequence_number, event_type, request_id, acknowledge_review_items
      INTO v_last_sequence, v_last_event_type, v_last_request_id, v_last_acknowledge_review_items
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
    ELSIF NEW.event_type = 'CLOSED'
       OR (NEW.event_type = 'STALE' AND NEW.sequence_number = 3) THEN
        IF NEW.sequence_number <> 3
           OR v_last_sequence <> 2
           OR v_last_event_type <> 'APPROVED'
           OR NEW.request_id <> v_last_request_id
           OR NEW.acknowledge_review_items IS DISTINCT FROM v_last_acknowledge_review_items
           OR v_period_status <> 'OPEN' THEN
            RAISE EXCEPTION 'Final close events require the latest approved close-run event'
                USING ERRCODE = '23514';
        END IF;

        SELECT id INTO v_latest_run_id
          FROM fiscal_period_close_runs
         WHERE organization_id = NEW.organization_id
           AND fiscal_period_id = v_period_id
         ORDER BY sequence_number DESC
         LIMIT 1;
        IF v_latest_run_id IS DISTINCT FROM NEW.close_run_id THEN
            RAISE EXCEPTION 'Only the latest close run can close a fiscal period'
                USING ERRCODE = '23514';
        END IF;
        IF NOT coalesce(v_actor_superuser, false)
           AND v_membership_role NOT IN ('OWNER', 'ADMIN') THEN
            RAISE EXCEPTION 'Fiscal-period closure requires an OWNER or ADMIN actor'
                USING ERRCODE = '23514';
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
"""


def upgrade() -> None:
    # The fiscal-period row is the per-period serialization mutex. All close-run
    # service paths and this trigger acquire it before reading/appending events.
    # Locking the close-run row itself would require UPDATE privilege on an
    # immutable register, which the runtime identity intentionally does not have.
    op.execute(
        _GUARD_FUNCTION.replace(
            "__RUN_ROW_LOCK__",
            "-- Serialization is provided by the fiscal-period row lock above.",
        )
    )


def downgrade() -> None:
    op.execute(
        _GUARD_FUNCTION.replace(
            "__RUN_ROW_LOCK__",
            """PERFORM 1
      FROM fiscal_period_close_runs
     WHERE organization_id = NEW.organization_id AND id = NEW.close_run_id
     FOR UPDATE;""",
        )
    )
