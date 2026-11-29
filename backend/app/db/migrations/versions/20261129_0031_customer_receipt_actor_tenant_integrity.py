"""Require active tenant actors for customer receipt lifecycle writes.

Revision ID: 20261129_0031
Revises: 20261129_0030
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261129_0031"
down_revision: Union[str, None] = "20261129_0030"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_assert_active_organization_actor(
            p_organization_id varchar,
            p_actor_id varchar
        )
        RETURNS void
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_actor_is_active boolean;
        BEGIN
            SELECT membership.is_active AND account_user.is_active
              INTO v_actor_is_active
              FROM organization_memberships AS membership
              JOIN users AS account_user
                ON account_user.id = membership.user_id
             WHERE membership.organization_id = p_organization_id
               AND membership.user_id = p_actor_id
             FOR SHARE OF membership, account_user;

            IF NOT FOUND OR v_actor_is_active IS NOT TRUE THEN
                RAISE EXCEPTION
                    'Customer receipt lifecycle actor must be an active user with active membership in the organization'
                    USING ERRCODE = '23514';
            END IF;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_enforce_customer_receipt_actor_membership()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_actor_id varchar;
        BEGIN
            v_actor_id := (to_jsonb(NEW) ->> TG_ARGV[0]);
            IF v_actor_id IS NULL OR btrim(v_actor_id) = '' THEN
                RAISE EXCEPTION 'Customer receipt lifecycle actor is required'
                    USING ERRCODE = '23514';
            END IF;

            PERFORM fip_assert_active_organization_actor(NEW.organization_id, v_actor_id);
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_receipts_actor_membership_guard
        BEFORE INSERT ON customer_receipts
        FOR EACH ROW
        EXECUTE FUNCTION fip_enforce_customer_receipt_actor_membership('created_by');
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_receipt_allocations_actor_membership_guard
        BEFORE INSERT ON customer_receipt_allocations
        FOR EACH ROW
        EXECUTE FUNCTION fip_enforce_customer_receipt_actor_membership('allocated_by');
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_customer_receipt_allocation_reversals_actor_membership_guard
        BEFORE INSERT ON customer_receipt_allocation_reversals
        FOR EACH ROW
        EXECUTE FUNCTION fip_enforce_customer_receipt_actor_membership('reversed_by');
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_customer_receipt_allocation_reversals_actor_membership_guard "
        "ON customer_receipt_allocation_reversals"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_customer_receipt_allocations_actor_membership_guard "
        "ON customer_receipt_allocations"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_customer_receipts_actor_membership_guard "
        "ON customer_receipts"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_enforce_customer_receipt_actor_membership()")
    op.execute("DROP FUNCTION IF EXISTS fip_assert_active_organization_actor(varchar, varchar)")
