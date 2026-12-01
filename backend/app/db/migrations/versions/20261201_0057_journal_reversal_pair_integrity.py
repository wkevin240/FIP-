"""Require a posted journal reversal to exactly offset its source lines.

Revision ID: 20261201_0057
Revises: 20261201_0056
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261201_0057"
down_revision: Union[str, None] = "20261201_0056"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_assert_journal_reversal_pair_integrity(
            p_organization_id text,
            p_original_journal_entry_id text
        )
        RETURNS void
        LANGUAGE plpgsql
        AS $fip$
        DECLARE
            v_original_status text;
            v_original_period_id text;
            v_reversal_id text;
            v_reversal_status text;
            v_reversal_period_id text;
        BEGIN
            SELECT status::text, fiscal_period_id
              INTO v_original_status, v_original_period_id
              FROM journal_entries
             WHERE organization_id = p_organization_id
               AND id = p_original_journal_entry_id;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Original journal entry for reversal integrity check was not found'
                    USING ERRCODE = '23503';
            END IF;

            SELECT id, status::text, fiscal_period_id
              INTO v_reversal_id, v_reversal_status, v_reversal_period_id
              FROM journal_entries
             WHERE organization_id = p_organization_id
               AND reversal_of_id = p_original_journal_entry_id;

            IF NOT FOUND THEN
                IF v_original_status = 'REVERSED' THEN
                    RAISE EXCEPTION 'A REVERSED journal must retain its posted reversal'
                        USING ERRCODE = '23514';
                END IF;
                RETURN;
            END IF;

            IF v_original_status IS DISTINCT FROM 'REVERSED'
               OR v_reversal_status IS DISTINCT FROM 'POSTED' THEN
                RAISE EXCEPTION 'A reversal pair must finish with a REVERSED source and a POSTED reversal'
                    USING ERRCODE = '23514';
            END IF;

            IF v_reversal_period_id IS DISTINCT FROM v_original_period_id THEN
                RAISE EXCEPTION 'A reversal journal must remain in the source fiscal period'
                    USING ERRCODE = '23514';
            END IF;

            -- Compare both directions so missing, extra, re-numbered, re-accounted,
            -- or incorrectly valued reversal lines are all rejected. Line numbers
            -- are unique within each journal, so EXCEPT is an exact set comparison.
            IF EXISTS (
                SELECT 1
                  FROM (
                      SELECT line_number, account_id, credit AS debit, debit AS credit
                        FROM journal_entry_lines
                       WHERE journal_entry_id = p_original_journal_entry_id
                      EXCEPT
                      SELECT line_number, account_id, debit, credit
                        FROM journal_entry_lines
                       WHERE journal_entry_id = v_reversal_id
                  ) AS missing_or_changed
            ) OR EXISTS (
                SELECT 1
                  FROM (
                      SELECT line_number, account_id, debit, credit
                        FROM journal_entry_lines
                       WHERE journal_entry_id = v_reversal_id
                      EXCEPT
                      SELECT line_number, account_id, credit AS debit, debit AS credit
                        FROM journal_entry_lines
                       WHERE journal_entry_id = p_original_journal_entry_id
                  ) AS extra_or_changed
            ) THEN
                RAISE EXCEPTION 'A reversal journal must exactly offset every source journal line'
                    USING ERRCODE = '23514';
            END IF;
        END;
        $fip$;
        """
    )

    # Do not silently install the stronger guard over an already inconsistent
    # historical pair. Existing reversals predate the maker-checker event stream,
    # so validate their journal-line equivalence without inventing approval events.
    op.execute(
        """
        DO $fip$
        DECLARE
            v_pair record;
        BEGIN
            FOR v_pair IN
                SELECT organization_id, id AS original_journal_entry_id
                  FROM journal_entries
                 WHERE status::text = 'REVERSED'
                UNION
                SELECT organization_id, reversal_of_id AS original_journal_entry_id
                  FROM journal_entries
                 WHERE reversal_of_id IS NOT NULL
            LOOP
                PERFORM fip_assert_journal_reversal_pair_integrity(
                    v_pair.organization_id,
                    v_pair.original_journal_entry_id
                );
            END LOOP;
        END;
        $fip$;
        """
    )

    # Strengthen the existing deferred status constraint without changing its
    # trigger identity. This also protects legacy reversal pairs when either
    # side of the pair is subsequently transitioned.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_journal_reversal_status_integrity()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $fip$
        DECLARE
            v_current_status text;
            v_current_reversal_of_id text;
        BEGIN
            IF TG_OP = 'UPDATE'
               AND OLD.reversal_of_id IS NOT NULL
               AND NEW.reversal_of_id IS DISTINCT FROM OLD.reversal_of_id
               AND EXISTS (
                    SELECT 1
                      FROM journal_entries original
                     WHERE original.organization_id = OLD.organization_id
                       AND original.id = OLD.reversal_of_id
                       AND original.status = 'REVERSED'
               ) THEN
                RAISE EXCEPTION
                    'A REVERSED journal entry must retain its POSTED reversal reference'
                    USING ERRCODE = '23514';
            END IF;

            -- This is a deferred constraint trigger. Multiple row changes may
            -- occur in one transaction (DRAFT reversal insert, then POSTED);
            -- validate the final stored row rather than the queued NEW snapshot.
            SELECT status::text, reversal_of_id
              INTO v_current_status, v_current_reversal_of_id
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.id;

            IF NOT FOUND THEN
                RETURN NEW;
            END IF;

            IF v_current_reversal_of_id IS NOT NULL
               AND EXISTS (
                    SELECT 1
                      FROM journal_entries original
                     WHERE original.organization_id = NEW.organization_id
                       AND original.id = v_current_reversal_of_id
                       AND original.status = 'REVERSED'
               )
               AND v_current_status <> 'POSTED' THEN
                RAISE EXCEPTION
                    'A reversal referenced by a REVERSED journal entry must remain POSTED'
                    USING ERRCODE = '23514';
            END IF;

            IF v_current_status = 'REVERSED' THEN
                PERFORM fip_assert_journal_reversal_pair_integrity(
                    NEW.organization_id,
                    NEW.id
                );
            ELSIF v_current_reversal_of_id IS NOT NULL
                  AND v_current_status = 'POSTED' THEN
                PERFORM fip_assert_journal_reversal_pair_integrity(
                    NEW.organization_id,
                    v_current_reversal_of_id
                );
            END IF;

            RETURN NEW;
        END;
        $fip$;
        """
    )

    # A POSTED status alone is not proof of a ledger posting. The approval
    # contract also verifies a one-to-one, value-identical ledger projection for
    # both the source journal and its reversal.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_assert_journal_ledger_postings_match(
            p_organization_id text,
            p_journal_entry_id text
        )
        RETURNS void
        LANGUAGE plpgsql
        AS $fip$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                  FROM journal_entries
                 WHERE organization_id = p_organization_id
                   AND id = p_journal_entry_id
                   AND status::text IN ('POSTED', 'REVERSED')
            ) THEN
                RAISE EXCEPTION 'A ledger projection check requires a POSTED or REVERSED journal'
                    USING ERRCODE = '23514';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM (
                      SELECT line.id AS journal_entry_line_id,
                             line.line_number,
                             line.account_id,
                             line.debit,
                             line.credit,
                             entry.fiscal_period_id,
                             entry.entry_date AS posting_date,
                             entry.organization_id
                        FROM journal_entry_lines line
                        JOIN journal_entries entry
                          ON entry.id = line.journal_entry_id
                       WHERE entry.organization_id = p_organization_id
                         AND entry.id = p_journal_entry_id
                      EXCEPT
                      SELECT posting.journal_entry_line_id,
                             posting.line_number,
                             posting.account_id,
                             posting.debit,
                             posting.credit,
                             posting.fiscal_period_id,
                             posting.posting_date,
                             posting.organization_id
                        FROM ledger_postings posting
                       WHERE posting.journal_entry_id = p_journal_entry_id
                  ) AS missing_or_changed
            ) OR EXISTS (
                SELECT 1
                  FROM (
                      SELECT posting.journal_entry_line_id,
                             posting.line_number,
                             posting.account_id,
                             posting.debit,
                             posting.credit,
                             posting.fiscal_period_id,
                             posting.posting_date,
                             posting.organization_id
                        FROM ledger_postings posting
                       WHERE posting.journal_entry_id = p_journal_entry_id
                      EXCEPT
                      SELECT line.id AS journal_entry_line_id,
                             line.line_number,
                             line.account_id,
                             line.debit,
                             line.credit,
                             entry.fiscal_period_id,
                             entry.entry_date AS posting_date,
                             entry.organization_id
                        FROM journal_entry_lines line
                        JOIN journal_entries entry
                          ON entry.id = line.journal_entry_id
                       WHERE entry.organization_id = p_organization_id
                         AND entry.id = p_journal_entry_id
                  ) AS extra_or_changed
            ) THEN
                RAISE EXCEPTION 'A posted journal must have one exact ledger posting for every journal line'
                    USING ERRCODE = '23514';
            END IF;
        END;
        $fip$;
        """
    )

    # An approval event is not durable unless its reversal journal and the
    # original REVERSED transition are committed with it in the same transaction.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_approved_journal_reversal_pair()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $fip$
        DECLARE
            v_latest_event_type text;
            v_latest_request_id text;
            v_latest_actor_id text;
            v_original_status text;
            v_reversal_id text;
            v_reversal_status text;
            v_reversal_period_id text;
            v_original_period_id text;
            v_reversal_creator text;
            v_reversal_poster text;
        BEGIN
            IF NEW.event_type <> 'REVERSAL_APPROVED' THEN
                RETURN NEW;
            END IF;

            SELECT event_type, request_id, actor_id
              INTO v_latest_event_type, v_latest_request_id, v_latest_actor_id
              FROM journal_entry_reversal_events
             WHERE organization_id = NEW.organization_id
               AND journal_entry_id = NEW.journal_entry_id
             ORDER BY sequence_number DESC
             LIMIT 1;

            IF v_latest_event_type IS DISTINCT FROM 'REVERSAL_APPROVED'
               OR v_latest_request_id IS DISTINCT FROM NEW.request_id
               OR v_latest_actor_id IS DISTINCT FROM NEW.actor_id THEN
                RAISE EXCEPTION 'An approved reversal event must remain the current decision for its source'
                    USING ERRCODE = '23514';
            END IF;

            SELECT status::text, fiscal_period_id
              INTO v_original_status, v_original_period_id
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND id = NEW.journal_entry_id;

            IF NOT FOUND OR v_original_status IS DISTINCT FROM 'REVERSED' THEN
                RAISE EXCEPTION 'An approved reversal event requires its source journal to be REVERSED'
                    USING ERRCODE = '23514';
            END IF;

            SELECT id, status::text, fiscal_period_id, created_by, posted_by
              INTO v_reversal_id, v_reversal_status, v_reversal_period_id,
                   v_reversal_creator, v_reversal_poster
              FROM journal_entries
             WHERE organization_id = NEW.organization_id
               AND reversal_of_id = NEW.journal_entry_id;

            IF NOT FOUND
               OR v_reversal_status IS DISTINCT FROM 'POSTED'
               OR v_reversal_period_id IS DISTINCT FROM v_original_period_id
               OR v_reversal_creator IS DISTINCT FROM NEW.actor_id
               OR v_reversal_poster IS DISTINCT FROM NEW.actor_id THEN
                RAISE EXCEPTION 'An approved reversal event requires its approver-created and approver-posted reversal journal'
                    USING ERRCODE = '23514';
            END IF;

            PERFORM fip_assert_journal_reversal_pair_integrity(
                NEW.organization_id,
                NEW.journal_entry_id
            );
            PERFORM fip_assert_journal_ledger_postings_match(
                NEW.organization_id,
                NEW.journal_entry_id
            );
            PERFORM fip_assert_journal_ledger_postings_match(
                NEW.organization_id,
                v_reversal_id
            );

            RETURN NEW;
        END;
        $fip$;
        """
    )
    op.execute(
        """
        CREATE CONSTRAINT TRIGGER trg_journal_reversal_approval_pair_integrity
        AFTER INSERT ON journal_entry_reversal_events
        DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_approved_journal_reversal_pair();
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DO $fip$
        BEGIN
            IF EXISTS (SELECT 1 FROM journal_entry_reversal_events)
               OR EXISTS (SELECT 1 FROM journal_entries WHERE reversal_of_id IS NOT NULL)
               OR EXISTS (SELECT 1 FROM journal_entries WHERE status = 'REVERSED') THEN
                RAISE EXCEPTION 'Cannot remove reversal-pair integrity while reversal lifecycle records exist'
                    USING ERRCODE = '55000';
            END IF;
        END;
        $fip$;
        """
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_journal_reversal_approval_pair_integrity ON journal_entry_reversal_events"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_guard_approved_journal_reversal_pair()")
    op.execute("DROP FUNCTION IF EXISTS fip_assert_journal_ledger_postings_match(text, text)")
    op.execute("DROP FUNCTION IF EXISTS fip_assert_journal_reversal_pair_integrity(text, text)")

    # Restore the exact status guard from revision 20260913_0022.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_journal_reversal_status_integrity()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $fip$
        BEGIN
            IF TG_OP = 'UPDATE'
               AND OLD.reversal_of_id IS NOT NULL
               AND NEW.reversal_of_id IS DISTINCT FROM OLD.reversal_of_id
               AND EXISTS (
                    SELECT 1
                      FROM journal_entries original
                     WHERE original.organization_id = OLD.organization_id
                       AND original.id = OLD.reversal_of_id
                       AND original.status = 'REVERSED'
               ) THEN
                RAISE EXCEPTION
                    'A REVERSED journal entry must retain its POSTED reversal reference'
                    USING ERRCODE = '23514';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM journal_entries original
                 WHERE original.organization_id = NEW.organization_id
                   AND original.reversal_of_id = NEW.id
                   AND original.status = 'REVERSED'
            ) AND NEW.status <> 'POSTED' THEN
                RAISE EXCEPTION
                    'A reversal referenced by a REVERSED journal entry must remain POSTED'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.status = 'REVERSED' AND NOT EXISTS (
                SELECT 1
                  FROM journal_entries reversal
                 WHERE reversal.organization_id = NEW.organization_id
                   AND reversal.reversal_of_id = NEW.id
                   AND reversal.status = 'POSTED'
            ) THEN
                RAISE EXCEPTION
                    'A journal entry can be REVERSED only when a POSTED reversal exists'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $fip$;
        """
    )
