"""Prevent reversal of a bank reconciliation while its linked journal entry is active.

Revision ID: 20261129_0038
Revises: 20261129_0037
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261129_0038"
down_revision: Union[str, None] = "20261129_0037"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_reconciliation_reversal_link_status()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_latest_link bank_reconciliation_ledger_links%ROWTYPE;
            v_has_link boolean;
            v_linked_entry_status text;
        BEGIN
            IF NEW.event_type <> 'REVERSED' THEN
                RETURN NEW;
            END IF;

            -- Use the same bank-movement serialization root as both application services.
            PERFORM 1
              FROM bank_transactions
             WHERE organization_id = NEW.organization_id
               AND id = NEW.bank_transaction_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Reconciliation bank transaction is not available in this tenant'
                    USING ERRCODE = '23514';
            END IF;

            SELECT * INTO v_latest_link
              FROM bank_reconciliation_ledger_links
             WHERE organization_id = NEW.organization_id
               AND reconciliation_event_id = NEW.previous_event_id
             ORDER BY link_sequence DESC
             LIMIT 1
             FOR UPDATE;
            v_has_link := FOUND;

            IF v_has_link THEN
                SELECT status::text
                  INTO v_linked_entry_status
                  FROM journal_entries
                 WHERE organization_id = NEW.organization_id
                   AND id = v_latest_link.journal_entry_id
                 FOR UPDATE;

                IF NOT FOUND OR v_linked_entry_status IS DISTINCT FROM 'REVERSED' THEN
                    RAISE EXCEPTION 'Linked journal entry must be reversed before reconciliation reversal'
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
        CREATE TRIGGER trg_bank_reconciliation_event_guard_ledger_link
        BEFORE INSERT ON bank_reconciliation_events
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_reconciliation_reversal_link_status();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_bank_reconciliation_event_guard_ledger_link ON bank_reconciliation_events"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS fip_guard_reconciliation_reversal_link_status()"
    )
