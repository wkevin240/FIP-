"""Enforce a non-owner, least-privilege PostgreSQL runtime identity.

Revision ID: 20261201_0058
Revises: 20261201_0057

The migration does not create credentials. Operators provision fip_user and
run Alembic as a separate, non-superuser owner of the application schema.
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261201_0058"
down_revision: Union[str, None] = "20261201_0057"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        DO $$
        DECLARE
            v_runtime_oid oid;
            v_runtime_can_login boolean;
            v_runtime_superuser boolean;
            v_runtime_createdb boolean;
            v_runtime_createrole boolean;
            v_runtime_replication boolean;
            v_runtime_bypassrls boolean;
            v_migration_oid oid;
            v_migration_superuser boolean;
            v_migration_createdb boolean;
            v_migration_createrole boolean;
            v_migration_replication boolean;
            v_migration_bypassrls boolean;
            v_database_owner oid;
            v_schema_owner oid;
        BEGIN
            SELECT oid, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
                   rolreplication, rolbypassrls
              INTO v_runtime_oid, v_runtime_can_login, v_runtime_superuser,
                   v_runtime_createdb, v_runtime_createrole,
                   v_runtime_replication, v_runtime_bypassrls
              FROM pg_roles
             WHERE rolname = 'fip_user';

            IF NOT FOUND THEN
                RAISE EXCEPTION
                    'Required runtime role fip_user does not exist; provision it before migration'
                    USING ERRCODE = '55000';
            END IF;

            IF NOT v_runtime_can_login
               OR v_runtime_superuser
               OR v_runtime_createdb
               OR v_runtime_createrole
               OR v_runtime_replication
               OR v_runtime_bypassrls THEN
                RAISE EXCEPTION
                    'fip_user must be LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'
                    USING ERRCODE = '55000';
            END IF;

            SELECT oid, rolsuper, rolcreatedb, rolcreaterole,
                   rolreplication, rolbypassrls
              INTO v_migration_oid, v_migration_superuser, v_migration_createdb,
                   v_migration_createrole, v_migration_replication,
                   v_migration_bypassrls
              FROM pg_roles
             WHERE rolname = current_user;

            IF NOT FOUND
               OR current_user = 'fip_user'
               OR v_migration_superuser
               OR v_migration_createdb
               OR v_migration_createrole
               OR v_migration_replication
               OR v_migration_bypassrls THEN
                RAISE EXCEPTION
                    'Run Alembic as a distinct non-superuser migration role without elevated role attributes'
                    USING ERRCODE = '55000';
            END IF;

            SELECT datdba
              INTO v_database_owner
              FROM pg_database
             WHERE datname = current_database();

            IF v_database_owner = v_runtime_oid THEN
                RAISE EXCEPTION 'fip_user must not own the application database'
                    USING ERRCODE = '55000';
            END IF;

            SELECT nspowner
              INTO v_schema_owner
              FROM pg_namespace
             WHERE nspname = 'public';

            IF v_schema_owner = v_runtime_oid THEN
                RAISE EXCEPTION 'fip_user must not own the public schema'
                    USING ERRCODE = '55000';
            END IF;

            IF v_schema_owner <> v_migration_oid
               OR NOT has_schema_privilege(current_user, 'public', 'CREATE') THEN
                RAISE EXCEPTION
                    'The Alembic identity must own the public schema and be able to create objects'
                    USING ERRCODE = '55000';
            END IF;

            IF pg_has_role(v_runtime_oid, v_migration_oid, 'MEMBER') THEN
                RAISE EXCEPTION
                    'fip_user must not be a member of the migration-owner role'
                    USING ERRCODE = '55000';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM pg_roles AS inherited_role
                 WHERE (
                       inherited_role.rolsuper
                       OR inherited_role.rolcreatedb
                       OR inherited_role.rolcreaterole
                       OR inherited_role.rolreplication
                       OR inherited_role.rolbypassrls
                       OR inherited_role.rolname IN (
                           'pg_read_all_data',
                           'pg_write_all_data',
                           'pg_read_server_files',
                           'pg_write_server_files',
                           'pg_execute_server_program'
                       )
                   )
                   AND pg_has_role(v_runtime_oid, inherited_role.oid, 'MEMBER')
            ) THEN
                RAISE EXCEPTION
                    'fip_user must not inherit or assume an elevated PostgreSQL role'
                    USING ERRCODE = '55000';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM pg_namespace AS namespace
                 WHERE left(namespace.nspname, 3) <> 'pg_'
                   AND namespace.nspname <> 'information_schema'
                   AND namespace.nspowner = v_runtime_oid
            ) THEN
                RAISE EXCEPTION
                    'fip_user must not own an application schema'
                    USING ERRCODE = '55000';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM pg_class AS relation
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = relation.relnamespace
                 WHERE left(namespace.nspname, 3) <> 'pg_'
                   AND namespace.nspname <> 'information_schema'
                   AND relation.relowner = v_runtime_oid
            ) THEN
                RAISE EXCEPTION
                    'fip_user must not own application relations'
                    USING ERRCODE = '55000';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM pg_proc AS procedure
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = procedure.pronamespace
                 WHERE left(namespace.nspname, 3) <> 'pg_'
                   AND namespace.nspname <> 'information_schema'
                   AND procedure.proowner = v_runtime_oid
            ) THEN
                RAISE EXCEPTION
                    'fip_user must not own application functions'
                    USING ERRCODE = '55000';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM pg_class AS relation
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = relation.relnamespace
                 WHERE namespace.nspname = 'public'
                   AND relation.relowner <> v_migration_oid
            ) THEN
                RAISE EXCEPTION
                    'The migration identity must own every relation in public'
                    USING ERRCODE = '55000';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM pg_proc AS procedure
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = procedure.pronamespace
                 WHERE namespace.nspname = 'public'
                   AND procedure.proowner <> v_migration_oid
            ) THEN
                RAISE EXCEPTION
                    'The migration identity must own every function in public'
                    USING ERRCODE = '55000';
            END IF;
        END;
        $$;
        """
    )

    # The database owner/DBA revokes database-level CREATE during provisioning.
    # The migration owner can revoke schema-level CREATE and all PUBLIC object
    # access within the application schema.
    op.execute("GRANT USAGE ON SCHEMA public TO fip_user")
    op.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC, fip_user")
    op.execute("REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM PUBLIC")
    op.execute("REVOKE ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC")

    # Existing operational tables remain writable by the runtime role, but
    # ownership and DDL stay with the migration identity.
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE "
        "ON ALL TABLES IN SCHEMA public TO fip_user"
    )
    op.execute(
        "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO fip_user"
    )

    # Keep future Alembic-created objects usable by the runtime identity.
    op.execute(
        """
        DO $$
        BEGIN
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
                'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO fip_user',
                current_user
            );
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
                'GRANT USAGE, SELECT ON SEQUENCES TO fip_user',
                current_user
            );
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
                'REVOKE ALL PRIVILEGES ON TABLES FROM PUBLIC',
                current_user
            );
            EXECUTE format(
                'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
                'REVOKE ALL PRIVILEGES ON SEQUENCES FROM PUBLIC',
                current_user
            );
        END;
        $$;
        """
    )

    # The application may read and append close evidence, but it cannot
    # rewrite, delete, truncate, reference or install triggers on these tables.
    op.execute(
        """
        REVOKE ALL PRIVILEGES ON TABLE
            fiscal_period_close_runs,
            fiscal_period_close_run_events
        FROM PUBLIC, fip_user
        """
    )
    op.execute(
        """
        GRANT SELECT, INSERT ON TABLE
            fiscal_period_close_runs,
            fiscal_period_close_run_events
        TO fip_user
        """
    )
    op.execute(
        "REVOKE ALL PRIVILEGES ON TABLE alembic_version FROM PUBLIC, fip_user"
    )

    op.execute(
        """
        DO $$
        BEGIN
            IF has_database_privilege('fip_user', current_database(), 'CREATE')
               OR EXISTS (
                    SELECT 1
                      FROM pg_namespace AS namespace
                     WHERE left(namespace.nspname, 3) <> 'pg_'
                       AND namespace.nspname <> 'information_schema'
                       AND has_schema_privilege('fip_user', namespace.oid, 'CREATE')
               ) THEN
                RAISE EXCEPTION
                    'fip_user must not have database or application-schema CREATE privileges'
                    USING ERRCODE = '55000';
            END IF;

            IF NOT has_table_privilege(
                       'fip_user', 'public.fiscal_period_close_runs', 'SELECT'
                   )
               OR NOT has_table_privilege(
                       'fip_user', 'public.fiscal_period_close_runs', 'INSERT'
                   )
               OR NOT has_table_privilege(
                       'fip_user', 'public.fiscal_period_close_run_events', 'SELECT'
                   )
               OR NOT has_table_privilege(
                       'fip_user', 'public.fiscal_period_close_run_events', 'INSERT'
                   ) THEN
                RAISE EXCEPTION
                    'fip_user requires SELECT and INSERT on close-run evidence'
                    USING ERRCODE = '55000';
            END IF;

            IF has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'UPDATE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'DELETE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'TRUNCATE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'TRIGGER'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_runs', 'REFERENCES'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'UPDATE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'DELETE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'TRUNCATE'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'TRIGGER'
               )
               OR has_table_privilege(
                   'fip_user', 'public.fiscal_period_close_run_events', 'REFERENCES'
               ) THEN
                RAISE EXCEPTION
                    'fip_user retains a forbidden privilege on close-run evidence'
                    USING ERRCODE = '55000';
            END IF;
        END;
        $$;
        """
    )


def downgrade() -> None:
    # Privilege hardening is intentionally monotonic. A schema rollback must
    # not restore PUBLIC access, runtime ownership, or DDL privileges.
    pass
