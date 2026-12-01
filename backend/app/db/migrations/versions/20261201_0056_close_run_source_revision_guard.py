"""Fence close-run approval and closure with database source revisions.

Revision ID: 20261201_0056
Revises: 20261201_0055
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261201_0056"
down_revision: Union[str, None] = "20261201_0055"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "fiscal_periods",
        sa.Column("source_revision", sa.BigInteger(), nullable=False, server_default="0"),
    )
    op.add_column(
        "fiscal_period_close_runs",
        sa.Column("source_revision", sa.BigInteger(), nullable=True),
    )
    op.create_check_constraint(
        "ck_fiscal_period_close_runs_source_revision_nonnegative",
        "fiscal_period_close_runs",
        "source_revision IS NULL OR source_revision >= 0",
    )
    op.create_check_constraint(
        "ck_fiscal_periods_source_revision_nonnegative",
        "fiscal_periods",
        "source_revision >= 0",
    )

    # Existing date-based AR/AP/Treasury guards already serialize on the period.
    # Make each successful source mutation advance the period's monotonic fence.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_lock_open_periods_for_dates(
            p_organization_id text,
            p_dates date[]
        )
        RETURNS void
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_period record;
        BEGIN
            FOR v_period IN
                SELECT id, status::text AS status
                  FROM fiscal_periods
                 WHERE organization_id = p_organization_id
                   AND EXISTS (
                       SELECT 1
                         FROM unnest(coalesce(p_dates, ARRAY[]::date[]))
                              AS requested_dates(target_date)
                        WHERE requested_dates.target_date
                              BETWEEN fiscal_periods.start_date AND fiscal_periods.end_date
                   )
                 ORDER BY start_date, id
                 FOR UPDATE
            LOOP
                IF v_period.status <> 'OPEN' THEN
                    RAISE EXCEPTION 'Financial source records can only be changed while their fiscal period is OPEN'
                        USING ERRCODE = '23514';
                END IF;
                UPDATE fiscal_periods
                   SET source_revision = source_revision + 1
                 WHERE organization_id = p_organization_id
                   AND id = v_period.id;
            END LOOP;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_touch_fiscal_period_source_revisions(
            p_organization_id text,
            p_period_ids text[]
        )
        RETURNS void
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_period record;
            v_expected_count bigint;
            v_seen_count bigint := 0;
        BEGIN
            SELECT count(DISTINCT period_id)
              INTO v_expected_count
              FROM unnest(coalesce(p_period_ids, ARRAY[]::text[])) AS requested(period_id)
             WHERE period_id IS NOT NULL;

            FOR v_period IN
                SELECT id, status::text AS status
                  FROM fiscal_periods
                 WHERE organization_id = p_organization_id
                   AND id = ANY(coalesce(p_period_ids, ARRAY[]::text[]))
                 ORDER BY start_date, id
                 FOR UPDATE
            LOOP
                IF v_period.status <> 'OPEN' THEN
                    RAISE EXCEPTION 'Financial source records can only be changed while their fiscal period is OPEN'
                        USING ERRCODE = '23514';
                END IF;
                UPDATE fiscal_periods
                   SET source_revision = source_revision + 1
                 WHERE organization_id = p_organization_id
                   AND id = v_period.id;
                v_seen_count := v_seen_count + 1;
            END LOOP;

            IF v_seen_count <> v_expected_count THEN
                RAISE EXCEPTION 'A fiscal period for a financial source mutation was not found'
                    USING ERRCODE = '23503';
            END IF;
        END;
        $$;
        """
    )

    # Cover general-ledger rows and source-to-journal provenance that participate
    # in the close checklist but do not use the date-based source-lock helper.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_bump_close_snapshot_source_revision()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_new jsonb;
            v_old jsonb;
            v_organization_id text;
            v_organization_min text;
            v_organization_max text;
            v_period_ids text[];
            v_journal_ids text[];
            v_link_ids text[];
            v_account_id text;
        BEGIN
            IF TG_OP <> 'DELETE' THEN
                v_new := to_jsonb(NEW);
            END IF;
            IF TG_OP <> 'INSERT' THEN
                v_old := to_jsonb(OLD);
            END IF;

            CASE TG_TABLE_NAME
                WHEN 'journal_entries' THEN
                    IF TG_OP = 'UPDATE'
                       AND v_new ->> 'organization_id' IS DISTINCT FROM v_old ->> 'organization_id' THEN
                        RAISE EXCEPTION 'Journal-entry organization cannot be changed'
                            USING ERRCODE = '23514';
                    END IF;
                    v_organization_id := coalesce(
                        v_new ->> 'organization_id',
                        v_old ->> 'organization_id'
                    );
                    v_period_ids := array_remove(
                        ARRAY[
                            v_new ->> 'fiscal_period_id',
                            v_old ->> 'fiscal_period_id'
                        ],
                        NULL
                    );

                WHEN 'journal_entry_lines' THEN
                    v_journal_ids := array_remove(
                        ARRAY[
                            v_new ->> 'journal_entry_id',
                            v_old ->> 'journal_entry_id'
                        ],
                        NULL
                    );
                    SELECT min(organization_id), max(organization_id),
                           array_agg(DISTINCT fiscal_period_id)
                      INTO v_organization_min, v_organization_max, v_period_ids
                      FROM journal_entries
                     WHERE id = ANY(v_journal_ids);
                    IF v_organization_min IS NULL THEN
                        IF TG_OP = 'DELETE' THEN
                            -- A cascading line delete is already covered by the
                            -- parent journal-entry DELETE trigger.
                            RETURN OLD;
                        END IF;
                        RAISE EXCEPTION 'Journal entry for line source revision was not found'
                            USING ERRCODE = '23503';
                    END IF;
                    IF v_organization_min IS DISTINCT FROM v_organization_max THEN
                        RAISE EXCEPTION 'Journal lines cannot move across organizations'
                            USING ERRCODE = '23514';
                    END IF;
                    v_organization_id := v_organization_min;

                WHEN 'ledger_postings' THEN
                    v_organization_id := coalesce(
                        v_new ->> 'organization_id',
                        v_old ->> 'organization_id'
                    );
                    v_period_ids := array_remove(
                        ARRAY[
                            v_new ->> 'fiscal_period_id',
                            v_old ->> 'fiscal_period_id'
                        ],
                        NULL
                    );

                WHEN 'journal_entry_reversal_events' THEN
                    v_organization_id := coalesce(
                        v_new ->> 'organization_id',
                        v_old ->> 'organization_id'
                    );
                    v_journal_ids := array_remove(
                        ARRAY[
                            v_new ->> 'journal_entry_id',
                            v_old ->> 'journal_entry_id'
                        ],
                        NULL
                    );
                    SELECT array_agg(DISTINCT fiscal_period_id)
                      INTO v_period_ids
                      FROM journal_entries
                     WHERE organization_id = v_organization_id
                       AND id = ANY(v_journal_ids);

                WHEN 'customer_invoice_journal_entries' THEN
                    v_organization_id := coalesce(
                        v_new ->> 'organization_id',
                        v_old ->> 'organization_id'
                    );
                    v_journal_ids := array_remove(
                        ARRAY[
                            v_new ->> 'journal_entry_id',
                            v_old ->> 'journal_entry_id'
                        ],
                        NULL
                    );
                    SELECT array_agg(DISTINCT fiscal_period_id)
                      INTO v_period_ids
                      FROM journal_entries
                     WHERE organization_id = v_organization_id
                       AND id = ANY(v_journal_ids);

                WHEN 'customer_invoice_journal_entry_void_events' THEN
                    v_organization_id := coalesce(
                        v_new ->> 'organization_id',
                        v_old ->> 'organization_id'
                    );
                    v_link_ids := array_remove(
                        ARRAY[
                            v_new ->> 'source_link_id',
                            v_old ->> 'source_link_id'
                        ],
                        NULL
                    );
                    SELECT array_agg(DISTINCT journal.fiscal_period_id)
                      INTO v_period_ids
                      FROM customer_invoice_journal_entries AS source_link
                      JOIN journal_entries AS journal
                        ON journal.organization_id = source_link.organization_id
                       AND journal.id = source_link.journal_entry_id
                     WHERE source_link.organization_id = v_organization_id
                       AND source_link.id = ANY(v_link_ids);

                WHEN 'supplier_invoice_journal_drafts' THEN
                    v_organization_id := coalesce(
                        v_new ->> 'organization_id',
                        v_old ->> 'organization_id'
                    );
                    v_journal_ids := array_remove(
                        ARRAY[
                            v_new ->> 'journal_entry_id',
                            v_old ->> 'journal_entry_id'
                        ],
                        NULL
                    );
                    SELECT array_agg(DISTINCT fiscal_period_id)
                      INTO v_period_ids
                      FROM journal_entries
                     WHERE organization_id = v_organization_id
                       AND id = ANY(v_journal_ids);

                ELSE
                    RAISE EXCEPTION 'Unsupported close-snapshot source revision table: %', TG_TABLE_NAME
                        USING ERRCODE = '55000';
            END CASE;

            IF v_period_ids IS NULL THEN
                RAISE EXCEPTION 'Fiscal period for close-snapshot source mutation was not found'
                    USING ERRCODE = '23503';
            END IF;

            PERFORM fip_touch_fiscal_period_source_revisions(
                v_organization_id,
                v_period_ids
            );

            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE TRIGGER trg_00_journal_entries_close_snapshot_revision
        BEFORE INSERT OR UPDATE OR DELETE ON journal_entries
        FOR EACH ROW EXECUTE FUNCTION fip_bump_close_snapshot_source_revision();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_journal_entry_lines_close_snapshot_revision
        BEFORE INSERT OR UPDATE OR DELETE ON journal_entry_lines
        FOR EACH ROW EXECUTE FUNCTION fip_bump_close_snapshot_source_revision();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_ledger_postings_close_snapshot_revision
        BEFORE INSERT ON ledger_postings
        FOR EACH ROW EXECUTE FUNCTION fip_bump_close_snapshot_source_revision();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_journal_reversal_events_close_snapshot_revision
        BEFORE INSERT ON journal_entry_reversal_events
        FOR EACH ROW EXECUTE FUNCTION fip_bump_close_snapshot_source_revision();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_customer_invoice_journal_entries_close_snapshot_revision
        BEFORE INSERT ON customer_invoice_journal_entries
        FOR EACH ROW EXECUTE FUNCTION fip_bump_close_snapshot_source_revision();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_customer_invoice_journal_void_events_close_snapshot_revision
        BEFORE INSERT ON customer_invoice_journal_entry_void_events
        FOR EACH ROW EXECUTE FUNCTION fip_bump_close_snapshot_source_revision();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_supplier_invoice_journal_drafts_close_snapshot_revision
        BEFORE INSERT ON supplier_invoice_journal_drafts
        FOR EACH ROW EXECUTE FUNCTION fip_bump_close_snapshot_source_revision();
        """
    )

    # Period date-boundary edits change the meaning of every checklist query.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_bump_fiscal_period_metadata_revision()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.start_date IS DISTINCT FROM OLD.start_date
               OR NEW.end_date IS DISTINCT FROM OLD.end_date
               OR NEW.fiscal_year_id IS DISTINCT FROM OLD.fiscal_year_id THEN
                IF OLD.status::text <> 'OPEN' THEN
                    RAISE EXCEPTION 'Fiscal-period boundaries can only change while the period is OPEN'
                        USING ERRCODE = '23514';
                END IF;
                NEW.source_revision := OLD.source_revision + 1;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_fiscal_period_metadata_source_revision
        BEFORE UPDATE OF start_date, end_date, fiscal_year_id ON fiscal_periods
        FOR EACH ROW EXECUTE FUNCTION fip_bump_fiscal_period_metadata_revision();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_fiscal_period_source_revision_monotonic()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.source_revision < OLD.source_revision THEN
                RAISE EXCEPTION 'Fiscal-period source revision cannot move backwards'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_fiscal_period_source_revision_monotonic
        BEFORE UPDATE OF source_revision ON fiscal_periods
        FOR EACH ROW EXECUTE FUNCTION fip_guard_fiscal_period_source_revision_monotonic();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_account_organization_with_references()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.organization_id IS DISTINCT FROM OLD.organization_id
               AND (
                   EXISTS (
                       SELECT 1
                         FROM accounts AS dependent
                        WHERE dependent.id <> OLD.id
                          AND (
                              dependent.parent_id = OLD.id
                              OR dependent.collective_account_id = OLD.id
                          )
                   )
                   OR EXISTS (
                       SELECT 1
                         FROM journal_entry_lines
                        WHERE account_id = OLD.id
                   )
                   OR EXISTS (
                       SELECT 1
                         FROM ledger_postings
                        WHERE account_id = OLD.id
                   )
               ) THEN
                RAISE EXCEPTION 'An account referenced by another account, a journal line or a ledger posting cannot move between organizations'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_account_reference_tenant_immutable
        BEFORE UPDATE OF organization_id ON accounts
        FOR EACH ROW EXECUTE FUNCTION fip_guard_account_organization_with_references();
        """
    )

    # Receipts, payments and bank transactions are date-scoped source rows too.
    # Extend their existing INSERT guards to updates/deletes rather than adding a
    # second trigger that would double-increment the revision.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_receipt_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM fip_lock_open_periods_for_dates(
                    OLD.organization_id,
                    ARRAY[OLD.receipt_date]
                );
                RETURN OLD;
            ELSIF TG_OP = 'UPDATE' THEN
                IF OLD.organization_id IS DISTINCT FROM NEW.organization_id THEN
                    RAISE EXCEPTION 'Customer receipt organization cannot be changed'
                        USING ERRCODE = '23514';
                END IF;
                PERFORM fip_lock_open_periods_for_dates(
                    NEW.organization_id,
                    ARRAY[OLD.receipt_date, NEW.receipt_date]
                );
            ELSE
                PERFORM fip_lock_open_periods_for_dates(
                    NEW.organization_id,
                    ARRAY[NEW.receipt_date]
                );
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_00_customer_receipt_period_lock ON customer_receipts")
    op.execute(
        """
        CREATE TRIGGER trg_00_customer_receipt_period_lock
        BEFORE INSERT OR UPDATE OR DELETE ON customer_receipts
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_receipt_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_payment_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM fip_lock_open_periods_for_dates(
                    OLD.organization_id,
                    ARRAY[OLD.payment_date]
                );
                RETURN OLD;
            ELSIF TG_OP = 'UPDATE' THEN
                IF OLD.organization_id IS DISTINCT FROM NEW.organization_id THEN
                    RAISE EXCEPTION 'Supplier payment organization cannot be changed'
                        USING ERRCODE = '23514';
                END IF;
                PERFORM fip_lock_open_periods_for_dates(
                    NEW.organization_id,
                    ARRAY[OLD.payment_date, NEW.payment_date]
                );
            ELSE
                PERFORM fip_lock_open_periods_for_dates(
                    NEW.organization_id,
                    ARRAY[NEW.payment_date]
                );
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_00_supplier_payment_period_lock ON supplier_payments")
    op.execute(
        """
        CREATE TRIGGER trg_00_supplier_payment_period_lock
        BEFORE INSERT OR UPDATE OR DELETE ON supplier_payments
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_payment_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_transaction_period_lock()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                PERFORM fip_lock_open_periods_for_dates(
                    OLD.organization_id,
                    ARRAY[OLD.transaction_date]
                );
                RETURN OLD;
            ELSIF TG_OP = 'UPDATE' THEN
                IF OLD.organization_id IS DISTINCT FROM NEW.organization_id THEN
                    RAISE EXCEPTION 'Bank transaction organization cannot be changed'
                        USING ERRCODE = '23514';
                END IF;
                PERFORM fip_lock_open_periods_for_dates(
                    NEW.organization_id,
                    ARRAY[OLD.transaction_date, NEW.transaction_date]
                );
            ELSE
                PERFORM fip_lock_open_periods_for_dates(
                    NEW.organization_id,
                    ARRAY[NEW.transaction_date]
                );
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_00_bank_transaction_period_lock ON bank_transactions")
    op.execute(
        """
        CREATE TRIGGER trg_00_bank_transaction_period_lock
        BEFORE INSERT OR UPDATE OR DELETE ON bank_transactions
        FOR EACH ROW EXECUTE FUNCTION fip_guard_bank_transaction_period_lock();
        """
    )

    # This SQL gate mirrors the hard GL controls in close_checklist. It is
    # evaluated by PostgreSQL when APPROVED/CLOSED events are inserted, so a
    # direct event insert cannot rely only on the snapshot's stored boolean.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_period_ledger_gate_passed(
            p_organization_id text,
            p_period_id text
        )
        RETURNS boolean
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_start_date date;
            v_end_date date;
            v_total_debit numeric;
            v_total_credit numeric;
        BEGIN
            SELECT start_date, end_date
              INTO v_start_date, v_end_date
              FROM fiscal_periods
             WHERE organization_id = p_organization_id
               AND id = p_period_id;
            IF NOT FOUND THEN
                RETURN false;
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM journal_entries
                 WHERE organization_id = p_organization_id
                   AND fiscal_period_id = p_period_id
                   AND status::text = 'DRAFT'
            ) THEN
                RETURN false;
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM journal_entries AS journal
                 WHERE journal.organization_id = p_organization_id
                   AND journal.fiscal_period_id = p_period_id
                   AND journal.status::text = 'POSTED'
                   AND (
                       SELECT event.event_type
                         FROM journal_entry_reversal_events AS event
                        WHERE event.organization_id = journal.organization_id
                          AND event.journal_entry_id = journal.id
                        ORDER BY event.sequence_number DESC
                        LIMIT 1
                   ) = 'REVERSAL_REQUESTED'
            ) THEN
                RETURN false;
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM journal_entry_lines AS line
                  JOIN journal_entries AS journal
                    ON journal.organization_id = p_organization_id
                   AND journal.id = line.journal_entry_id
                  LEFT JOIN ledger_postings AS posting
                    ON posting.organization_id = p_organization_id
                   AND posting.journal_entry_id = journal.id
                   AND posting.journal_entry_line_id = line.id
                   AND posting.fiscal_period_id = p_period_id
                   AND posting.posting_date BETWEEN v_start_date AND v_end_date
                 WHERE journal.fiscal_period_id = p_period_id
                   AND journal.entry_date BETWEEN v_start_date AND v_end_date
                   AND journal.status::text IN ('POSTED', 'REVERSED')
                   AND (
                       posting.id IS NULL
                       OR posting.account_id IS DISTINCT FROM line.account_id
                       OR posting.debit IS DISTINCT FROM line.debit
                       OR posting.credit IS DISTINCT FROM line.credit
                       OR posting.fiscal_period_id IS DISTINCT FROM journal.fiscal_period_id
                   )
            ) THEN
                RETURN false;
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM ledger_postings AS posting
                  LEFT JOIN journal_entries AS journal
                    ON journal.organization_id = posting.organization_id
                   AND journal.id = posting.journal_entry_id
                  LEFT JOIN journal_entry_lines AS line
                    ON line.journal_entry_id = posting.journal_entry_id
                   AND line.id = posting.journal_entry_line_id
                  LEFT JOIN accounts AS account
                    ON account.id = posting.account_id
                   AND account.organization_id = p_organization_id
                 WHERE posting.organization_id = p_organization_id
                   AND posting.fiscal_period_id = p_period_id
                   AND posting.posting_date BETWEEN v_start_date AND v_end_date
                   AND (
                       journal.id IS NULL
                       OR line.id IS NULL
                       OR account.id IS NULL
                       OR journal.status::text NOT IN ('POSTED', 'REVERSED')
                       OR journal.fiscal_period_id IS DISTINCT FROM p_period_id
                       OR journal.entry_date NOT BETWEEN v_start_date AND v_end_date
                       OR line.account_id IS DISTINCT FROM posting.account_id
                       OR line.debit IS DISTINCT FROM posting.debit
                       OR line.credit IS DISTINCT FROM posting.credit
                   )
            ) THEN
                RETURN false;
            END IF;

            SELECT coalesce(sum(posting.debit), 0),
                   coalesce(sum(posting.credit), 0)
              INTO v_total_debit, v_total_credit
              FROM ledger_postings AS posting
              JOIN accounts AS account
                ON account.id = posting.account_id
               AND account.organization_id = p_organization_id
             WHERE posting.organization_id = p_organization_id
               AND posting.fiscal_period_id = p_period_id
               AND posting.posting_date BETWEEN v_start_date AND v_end_date;

            RETURN v_total_debit = v_total_credit;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_close_run_source_revision()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_period_id text;
            v_run_source_revision bigint;
            v_period_source_revision bigint;
        BEGIN
            IF NEW.event_type NOT IN ('APPROVED', 'CLOSED') THEN
                RETURN NEW;
            END IF;

            SELECT fiscal_period_id, source_revision
              INTO v_period_id, v_run_source_revision
              FROM fiscal_period_close_runs
             WHERE organization_id = NEW.organization_id
               AND id = NEW.close_run_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Fiscal period close run not found for source-revision guard'
                    USING ERRCODE = '23503';
            END IF;

            SELECT source_revision
              INTO v_period_source_revision
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id
               AND id = v_period_id
             FOR UPDATE;
            IF NOT FOUND
               OR v_run_source_revision IS NULL
               OR v_run_source_revision IS DISTINCT FROM v_period_source_revision THEN
                RAISE EXCEPTION 'Close-run source data changed after snapshot capture'
                    USING ERRCODE = '23514';
            END IF;

            IF NOT fip_period_ledger_gate_passed(NEW.organization_id, v_period_id) THEN
                RAISE EXCEPTION 'Current general-ledger close gates are not passed'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_fiscal_period_close_run_event_source_revision_guard
        BEFORE INSERT ON fiscal_period_close_run_events
        FOR EACH ROW EXECUTE FUNCTION fip_guard_close_run_source_revision();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_period_close_source_revision()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_latest_run_id text;
            v_run_source_revision bigint;
            v_latest_event_type text;
        BEGIN
            IF NEW.status::text <> 'CLOSED' OR OLD.status::text = 'CLOSED' THEN
                RETURN NEW;
            END IF;

            SELECT id, source_revision
              INTO v_latest_run_id, v_run_source_revision
              FROM fiscal_period_close_runs
             WHERE organization_id = NEW.organization_id
               AND fiscal_period_id = NEW.id
             ORDER BY sequence_number DESC
             LIMIT 1;
            IF NOT FOUND
               OR v_run_source_revision IS NULL
               OR v_run_source_revision IS DISTINCT FROM NEW.source_revision THEN
                RAISE EXCEPTION 'Fiscal period close-run snapshot is not current'
                    USING ERRCODE = '23514';
            END IF;

            SELECT event_type
              INTO v_latest_event_type
              FROM fiscal_period_close_run_events
             WHERE organization_id = NEW.organization_id
               AND close_run_id = v_latest_run_id
             ORDER BY sequence_number DESC
             LIMIT 1;
            IF v_latest_event_type IS DISTINCT FROM 'CLOSED' THEN
                RAISE EXCEPTION 'A current CLOSED close-run event is required'
                    USING ERRCODE = '23514';
            END IF;

            IF NOT fip_period_ledger_gate_passed(NEW.organization_id, NEW.id) THEN
                RAISE EXCEPTION 'Current general-ledger close gates are not passed'
                    USING ERRCODE = '23514';
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_00_fiscal_period_close_source_revision_guard
        BEFORE UPDATE OF status ON fiscal_periods
        FOR EACH ROW EXECUTE FUNCTION fip_guard_period_close_source_revision();
        """
    )

    # The database assigns both the run sequence and the source revision while
    # holding the fiscal-period row lock. Legacy runs remain NULL and cannot be
    # approved or closed without a new snapshot.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_assign_fiscal_period_close_run_sequence()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            v_period_status text;
            v_period_source_revision bigint;
        BEGIN
            SELECT status::text, source_revision
              INTO v_period_status, v_period_source_revision
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id
               AND id = NEW.fiscal_period_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Fiscal period for close run was not found'
                    USING ERRCODE = '23503';
            END IF;
            IF v_period_status <> 'OPEN' THEN
                RAISE EXCEPTION 'Close runs can only be created for OPEN fiscal periods'
                    USING ERRCODE = '23514';
            END IF;

            SELECT coalesce(max(sequence_number), 0) + 1
              INTO NEW.sequence_number
              FROM fiscal_period_close_runs
             WHERE organization_id = NEW.organization_id
               AND fiscal_period_id = NEW.fiscal_period_id;
            NEW.source_revision := v_period_source_revision;
            RETURN NEW;
        END;
        $$;
        """
    )




def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_fiscal_period_close_source_revision_guard ON fiscal_periods"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_guard_period_close_source_revision()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_fiscal_period_close_run_event_source_revision_guard "
        "ON fiscal_period_close_run_events"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_guard_close_run_source_revision()")
    op.execute("DROP FUNCTION IF EXISTS fip_period_ledger_gate_passed(text, text)")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_account_reference_tenant_immutable ON accounts"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_guard_account_organization_with_references()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_fiscal_period_source_revision_monotonic ON fiscal_periods"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_guard_fiscal_period_source_revision_monotonic()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_fiscal_period_metadata_source_revision ON fiscal_periods"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_bump_fiscal_period_metadata_revision()")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_supplier_invoice_journal_drafts_close_snapshot_revision "
        "ON supplier_invoice_journal_drafts"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_customer_invoice_journal_void_events_close_snapshot_revision "
        "ON customer_invoice_journal_entry_void_events"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_customer_invoice_journal_entries_close_snapshot_revision "
        "ON customer_invoice_journal_entries"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_journal_reversal_events_close_snapshot_revision "
        "ON journal_entry_reversal_events"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_ledger_postings_close_snapshot_revision ON ledger_postings"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_journal_entry_lines_close_snapshot_revision ON journal_entry_lines"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_00_journal_entries_close_snapshot_revision ON journal_entries"
    )
    op.execute("DROP FUNCTION IF EXISTS fip_bump_close_snapshot_source_revision()")
    op.execute(
        "DROP FUNCTION IF EXISTS fip_touch_fiscal_period_source_revisions(text, text[])"
    )

    # Restore the original date-lock helper used by migrations 0050-0053.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_lock_open_periods_for_dates(
            p_organization_id text,
            p_dates date[]
        )
        RETURNS void
        LANGUAGE plpgsql
        AS $$
        DECLARE
            v_period record;
        BEGIN
            FOR v_period IN
                SELECT id, status
                  FROM fiscal_periods
                 WHERE organization_id = p_organization_id
                   AND EXISTS (
                       SELECT 1
                         FROM unnest(coalesce(p_dates, ARRAY[]::date[]))
                              AS requested_dates(target_date)
                        WHERE requested_dates.target_date
                              BETWEEN fiscal_periods.start_date AND fiscal_periods.end_date
                   )
                 ORDER BY start_date, id
                 FOR UPDATE
            LOOP
                IF v_period.status::text <> 'OPEN' THEN
                    RAISE EXCEPTION 'Financial source records can only be changed while their fiscal period is OPEN'
                        USING ERRCODE = '23514';
                END IF;
            END LOOP;
        END;
        $$;
        """
    )

    # Restore the sequence trigger function from migration 0054 before
    # dropping the source_revision column it no longer knows about.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_assign_fiscal_period_close_run_sequence()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            v_period_status text;
        BEGIN
            SELECT status::text
              INTO v_period_status
              FROM fiscal_periods
             WHERE organization_id = NEW.organization_id
               AND id = NEW.fiscal_period_id
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Fiscal period for close run was not found'
                    USING ERRCODE = '23503';
            END IF;
            IF v_period_status <> 'OPEN' THEN
                RAISE EXCEPTION 'Close runs can only be created for OPEN fiscal periods'
                    USING ERRCODE = '23514';
            END IF;

            SELECT coalesce(max(sequence_number), 0) + 1
              INTO NEW.sequence_number
              FROM fiscal_period_close_runs
             WHERE organization_id = NEW.organization_id
               AND fiscal_period_id = NEW.fiscal_period_id;
            RETURN NEW;
        END;
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_customer_receipt_period_lock()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[NEW.receipt_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_00_customer_receipt_period_lock ON customer_receipts")
    op.execute(
        """
        CREATE TRIGGER trg_00_customer_receipt_period_lock
        BEFORE INSERT ON customer_receipts
        FOR EACH ROW EXECUTE FUNCTION fip_guard_customer_receipt_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_supplier_payment_period_lock()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[NEW.payment_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_00_supplier_payment_period_lock ON supplier_payments")
    op.execute(
        """
        CREATE TRIGGER trg_00_supplier_payment_period_lock
        BEFORE INSERT ON supplier_payments
        FOR EACH ROW EXECUTE FUNCTION fip_guard_supplier_payment_period_lock();
        """
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_bank_transaction_period_lock()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM fip_lock_open_periods_for_dates(
                NEW.organization_id,
                ARRAY[NEW.transaction_date]
            );
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute("DROP TRIGGER IF EXISTS trg_00_bank_transaction_period_lock ON bank_transactions")
    op.execute(
        """
        CREATE TRIGGER trg_00_bank_transaction_period_lock
        BEFORE INSERT ON bank_transactions
        FOR EACH ROW EXECUTE FUNCTION fip_guard_bank_transaction_period_lock();
        """
    )

    op.drop_constraint(
        "ck_fiscal_period_close_runs_source_revision_nonnegative",
        "fiscal_period_close_runs",
        type_="check",
    )
    op.drop_constraint(
        "ck_fiscal_periods_source_revision_nonnegative",
        "fiscal_periods",
        type_="check",
    )
    op.drop_column("fiscal_period_close_runs", "source_revision")
    op.drop_column("fiscal_periods", "source_revision")
