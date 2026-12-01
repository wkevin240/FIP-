"""Require fresh audit evidence for a CLOSED-to-OPEN fiscal-period transition.

Revision ID: 20261201_0055
Revises: 20261201_0054
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261201_0055"
down_revision: Union[str, None] = "20261201_0054"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_require_close_event_before_period_close()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            v_latest_run_id text;
            v_latest_event_type text;
            v_latest_close_audit_sequence integer;
            v_reopen_audit_sequence integer;
            v_reopen_actor_id text;
            v_reopen_payload jsonb;
            v_actor_active boolean;
            v_actor_superuser boolean;
            v_membership_active boolean;
            v_membership_role text;
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status::text <> 'OPEN' THEN
                    RAISE EXCEPTION 'Fiscal periods must be created OPEN'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.status::text = 'CLOSED' AND OLD.status::text <> 'CLOSED' THEN
                SELECT id INTO v_latest_run_id
                  FROM fiscal_period_close_runs
                 WHERE organization_id = NEW.organization_id
                   AND fiscal_period_id = NEW.id
                 ORDER BY sequence_number DESC
                 LIMIT 1;
                IF v_latest_run_id IS NULL THEN
                    RAISE EXCEPTION 'A current approved close run is required before closing a fiscal period'
                        USING ERRCODE = '23514';
                END IF;

                SELECT event_type INTO v_latest_event_type
                  FROM fiscal_period_close_run_events
                 WHERE organization_id = NEW.organization_id
                   AND close_run_id = v_latest_run_id
                 ORDER BY sequence_number DESC
                 LIMIT 1;
                IF v_latest_event_type IS DISTINCT FROM 'CLOSED' THEN
                    RAISE EXCEPTION 'A CLOSED close-run event is required before closing a fiscal period'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF OLD.status::text = 'CLOSED' AND NEW.status::text = 'OPEN' THEN
                SELECT coalesce(max(sequence_no), 0)
                  INTO v_latest_close_audit_sequence
                  FROM audit_logs
                 WHERE organization_id = NEW.organization_id
                   AND action = 'FISCAL_PERIOD_CLOSED'
                   AND entity_type = 'fiscal_period'
                   AND entity_id = NEW.id;

                SELECT sequence_no, actor_id, payload_json::jsonb
                  INTO v_reopen_audit_sequence, v_reopen_actor_id, v_reopen_payload
                  FROM audit_logs
                 WHERE organization_id = NEW.organization_id
                   AND action = 'FISCAL_PERIOD_REOPENED'
                   AND entity_type = 'fiscal_period'
                   AND entity_id = NEW.id
                   AND sequence_no > v_latest_close_audit_sequence
                 ORDER BY sequence_no DESC
                 LIMIT 1;
                IF NOT FOUND THEN
                    RAISE EXCEPTION 'A fresh FISCAL_PERIOD_REOPENED audit event is required before reopening a fiscal period'
                        USING ERRCODE = '23514';
                END IF;
                IF v_reopen_audit_sequence IS DISTINCT FROM (
                    SELECT max(sequence_no)
                      FROM audit_logs
                     WHERE organization_id = NEW.organization_id
                ) THEN
                    RAISE EXCEPTION 'Fiscal-period reopen audit event must be the latest organization audit record'
                        USING ERRCODE = '23514';
                END IF;

                IF v_reopen_payload ->> 'previous_status' IS DISTINCT FROM 'CLOSED'
                   OR v_reopen_payload ->> 'resulting_status' IS DISTINCT FROM 'OPEN'
                   OR nullif(trim(v_reopen_payload ->> 'reason'), '') IS NULL THEN
                    RAISE EXCEPTION 'Fiscal-period reopen audit evidence is incomplete'
                        USING ERRCODE = '23514';
                END IF;

                SELECT is_active, is_superuser
                  INTO v_actor_active, v_actor_superuser
                  FROM users
                 WHERE id = v_reopen_actor_id
                 FOR SHARE;
                IF NOT FOUND OR NOT v_actor_active THEN
                    RAISE EXCEPTION 'Fiscal-period reopen actor must be an active user'
                        USING ERRCODE = '23514';
                END IF;

                SELECT is_active, role::text
                  INTO v_membership_active, v_membership_role
                  FROM organization_memberships
                 WHERE organization_id = NEW.organization_id
                   AND user_id = v_reopen_actor_id
                 FOR SHARE;
                IF NOT FOUND OR NOT v_membership_active THEN
                    RAISE EXCEPTION 'Fiscal-period reopen actor must be an active organization member'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT coalesce(v_actor_superuser, false)
                   AND v_membership_role NOT IN ('OWNER', 'ADMIN') THEN
                    RAISE EXCEPTION 'Fiscal-period reopening requires an OWNER or ADMIN actor'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_require_close_event_before_period_close()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            v_latest_run_id text;
            v_latest_event_type text;
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status::text <> 'OPEN' THEN
                    RAISE EXCEPTION 'Fiscal periods must be created OPEN'
                        USING ERRCODE = '23514';
                END IF;
            ELSIF NEW.status::text = 'CLOSED' AND OLD.status::text <> 'CLOSED' THEN
                SELECT id INTO v_latest_run_id
                  FROM fiscal_period_close_runs
                 WHERE organization_id = NEW.organization_id
                   AND fiscal_period_id = NEW.id
                 ORDER BY sequence_number DESC
                 LIMIT 1;
                IF v_latest_run_id IS NULL THEN
                    RAISE EXCEPTION 'A current approved close run is required before closing a fiscal period'
                        USING ERRCODE = '23514';
                END IF;

                SELECT event_type INTO v_latest_event_type
                  FROM fiscal_period_close_run_events
                 WHERE organization_id = NEW.organization_id
                   AND close_run_id = v_latest_run_id
                 ORDER BY sequence_number DESC
                 LIMIT 1;
                IF v_latest_event_type IS DISTINCT FROM 'CLOSED' THEN
                    RAISE EXCEPTION 'A CLOSED close-run event is required before closing a fiscal period'
                        USING ERRCODE = '23514';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
