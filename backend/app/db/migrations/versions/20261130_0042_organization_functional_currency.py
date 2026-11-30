"""Add a one-time organization functional-currency setting.

Revision ID: 20261130_0042
Revises: 20261130_0041
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261130_0042"
down_revision: Union[str, None] = "20261130_0041"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "organizations",
        sa.Column("functional_currency_code", sa.String(length=3), nullable=True),
    )
    op.create_check_constraint(
        "ck_organizations_functional_currency_code",
        "organizations",
        "functional_currency_code IS NULL OR functional_currency_code ~ '^[A-Z]{3}$'",
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_guard_organization_functional_currency()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.functional_currency_code IS NOT NULL
               AND NEW.functional_currency_code IS DISTINCT FROM OLD.functional_currency_code THEN
                RAISE EXCEPTION
                    'Organization functional currency is immutable once configured'
                    USING ERRCODE = '55000';
            END IF;

            IF OLD.functional_currency_code IS NULL
               AND NEW.functional_currency_code IS NOT NULL THEN
                PERFORM 1
                  FROM journal_entries
                 WHERE organization_id = OLD.id
                 LIMIT 1;
                IF FOUND THEN
                    RAISE EXCEPTION
                        'Functional currency must be configured before the first journal entry'
                        USING ERRCODE = '55000';
                END IF;
            END IF;

            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_organization_functional_currency_guard
        BEFORE UPDATE OF functional_currency_code ON organizations
        FOR EACH ROW
        EXECUTE FUNCTION fip_guard_organization_functional_currency();
        """
    )

    # Journal inserts take the same organization-row lock as currency setup.
    # This closes the race where a first journal could be inserted while the
    # one-time currency configuration is checking for historical journal rows.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fip_lock_organization_before_journal_entry_insert()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            PERFORM 1
              FROM organizations
             WHERE id = NEW.organization_id
             FOR UPDATE;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_journal_entry_lock_organization
        BEFORE INSERT ON journal_entries
        FOR EACH ROW
        EXECUTE FUNCTION fip_lock_organization_before_journal_entry_insert();
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_journal_entry_lock_organization ON journal_entries"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS fip_lock_organization_before_journal_entry_insert()"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_organization_functional_currency_guard ON organizations"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS fip_guard_organization_functional_currency()"
    )
    op.drop_constraint(
        "ck_organizations_functional_currency_code",
        "organizations",
        type_="check",
    )
    op.drop_column("organizations", "functional_currency_code")
