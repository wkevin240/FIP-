"""Prevent TRUNCATE from bypassing Treasury source immutability.

Revision ID: 20261202_0061
Revises: 20261201_0060
"""

from typing import Sequence, Union

from alembic import op

from app.db.migration_runtime_role import configured_runtime_role_sql


revision: str = "20261202_0061"
down_revision: Union[str, None] = "20261201_0060"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_PROTECTED_TABLES = (
    ("treasury_bank_accounts", "trg_treasury_bank_accounts_no_truncate"),
    ("bank_statement_imports", "trg_bank_statement_imports_no_truncate"),
    ("bank_transactions", "trg_bank_transactions_no_truncate"),
    ("bank_statement_import_lines", "trg_bank_statement_import_lines_no_truncate"),
)


def upgrade() -> None:
    _, runtime_role_identifier, _ = configured_runtime_role_sql()
    table_list = ", ".join(f"public.{table_name}" for table_name, _ in _PROTECTED_TABLES)

    # TRUNCATE bypasses row-level UPDATE/DELETE triggers. Remove the privilege
    # from both PUBLIC and the configured API identity, then add a statement
    # trigger as a database-level backstop for privileged operational roles.
    op.execute(f"REVOKE TRUNCATE ON TABLE {table_list} FROM PUBLIC")
    op.execute(
        f"REVOKE TRUNCATE ON TABLE {table_list} FROM {runtime_role_identifier}"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.fip_reject_treasury_source_truncate()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $fip$
        BEGIN
            RAISE EXCEPTION
                'TRUNCATE is not allowed on protected Treasury source tables'
                USING ERRCODE = '55000';
        END;
        $fip$;
        """
    )

    for table_name, trigger_name in _PROTECTED_TABLES:
        op.execute(
            f"""
            CREATE TRIGGER {trigger_name}
            BEFORE TRUNCATE ON public.{table_name}
            FOR EACH STATEMENT
            EXECUTE FUNCTION public.fip_reject_treasury_source_truncate();
            """
        )


def downgrade() -> None:
    # Keep TRUNCATE revoked after downgrade; the API never needs this privilege.
    for table_name, trigger_name in _PROTECTED_TABLES:
        op.execute(
            f"DROP TRIGGER IF EXISTS {trigger_name} ON public.{table_name}"
        )
    op.execute(
        "DROP FUNCTION IF EXISTS public.fip_reject_treasury_source_truncate()"
    )
