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
    _, runtime_role_identifier, runtime_role_literal = configured_runtime_role_sql()
    table_list = ", ".join(f"public.{table_name}" for table_name, _ in _PROTECTED_TABLES)

    # TRUNCATE bypasses row-level UPDATE/DELETE triggers. Remove the privilege
    # from both PUBLIC and the configured API identity, then add a statement
    # trigger as a database-level backstop for privileged operational roles.
    op.execute(f"REVOKE TRUNCATE ON TABLE {table_list} FROM PUBLIC")
    op.execute(
        f"REVOKE TRUNCATE ON TABLE {table_list} FROM {runtime_role_identifier}"
    )

    # A direct REVOKE does not remove privileges that the runtime can obtain
    # by assuming another role. Fail closed for both inherited and SET ROLE
    # paths, including transitive memberships, before installing the triggers.
    op.execute(
        f"""
        DO $fip$
        DECLARE
            v_runtime_role name := {runtime_role_literal}::name;
            v_table_name text;
        BEGIN
            FOREACH v_table_name IN ARRAY ARRAY[
                'treasury_bank_accounts',
                'bank_statement_imports',
                'bank_transactions',
                'bank_statement_import_lines'
            ]
            LOOP
                IF has_table_privilege(
                       v_runtime_role,
                       format('public.%I', v_table_name),
                       'TRUNCATE'
                   )
                   OR EXISTS (
                       SELECT 1
                         FROM pg_roles AS inherited_role
                        WHERE pg_has_role(
                                  v_runtime_role,
                                  inherited_role.oid,
                                  'MEMBER'
                              )
                          AND has_table_privilege(
                                  inherited_role.oid,
                                  format('public.%I', v_table_name),
                                  'TRUNCATE'
                              )
                   ) THEN
                    RAISE EXCEPTION
                        'Configured API runtime role % retains direct or assumable TRUNCATE privilege on public.%',
                        v_runtime_role,
                        v_table_name
                        USING ERRCODE = '42501';
                END IF;
            END LOOP;
        END;
        $fip$;
        """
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
