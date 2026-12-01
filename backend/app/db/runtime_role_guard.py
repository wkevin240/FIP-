"""Fail closed when the API connects with database-owner privileges.

The runtime identity must be a direct, non-privileged login. It must not own
application objects or be able to assume the role of an object owner. Close-run
registers have an additional read/append-only ACL contract.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


PROTECTED_TABLES = (
    "fiscal_period_close_runs",
    "fiscal_period_close_run_events",
)


class RuntimeDatabaseRoleError(RuntimeError):
    """The configured database identity exceeds the runtime privilege boundary."""


async def assert_runtime_database_role(
    session: AsyncSession,
    *,
    expected_role: str,
) -> None:
    role = (
        await session.execute(
            text(
                """
                SELECT current_user AS current_role,
                       session_user AS login_role,
                       role.rolcanlogin,
                       role.rolsuper,
                       role.rolbypassrls,
                       role.rolcreaterole,
                       role.rolcreatedb,
                       role.rolreplication
                  FROM pg_roles AS role
                 WHERE role.rolname = current_user
                """
            )
        )
    ).mappings().one_or_none()
    if role is None:
        raise RuntimeDatabaseRoleError("The PostgreSQL runtime role could not be resolved")

    violations: list[str] = []
    current_role = role["current_role"]
    if current_role != expected_role:
        violations.append("current_user does not match POSTGRES_USER")
    if role["login_role"] != current_role:
        violations.append("session_user differs from current_user; role switching is not allowed")
    if not role["rolcanlogin"]:
        violations.append("runtime identity is not a LOGIN role")
    if role["rolsuper"]:
        violations.append("runtime role is a superuser")
    if role["rolbypassrls"]:
        violations.append("runtime role has BYPASSRLS")
    if role["rolcreaterole"] or role["rolcreatedb"]:
        violations.append("runtime role can create database roles or databases")
    if role["rolreplication"]:
        violations.append("runtime role has replication privileges")

    dangerous_memberships = (
        await session.execute(
            text(
                """
                SELECT role.rolname
                  FROM pg_roles AS role
                 WHERE role.rolname <> :current_role
                   AND (
                       role.rolsuper
                       OR role.rolbypassrls
                       OR role.rolcreaterole
                       OR role.rolcreatedb
                       OR role.rolreplication
                   )
                   AND pg_has_role(:current_role, role.oid, 'MEMBER')
                 ORDER BY role.rolname
                """
            ),
            {"current_role": current_role},
        )
    ).mappings().all()
    if dangerous_memberships:
        violations.append(
            "runtime role is a member of privileged roles: "
            + ", ".join(row["rolname"] for row in dangerous_memberships)
        )

    database = (
        await session.execute(
            text(
                """
                SELECT pg_get_userbyid(datdba) AS owner_role,
                       pg_has_role(current_user, datdba, 'MEMBER') AS member_of_owner,
                       has_database_privilege(
                           current_user, current_database(), 'CREATE'
                       ) AS can_create
                  FROM pg_database
                 WHERE datname = current_database()
                """
            )
        )
    ).mappings().one_or_none()
    if database is None:
        violations.append("the current PostgreSQL database could not be resolved")
    else:
        if database["owner_role"] == current_role or database["member_of_owner"]:
            violations.append("runtime role owns or can assume the current database owner role")
        if database["can_create"]:
            violations.append("runtime role can CREATE schemas in the current database")

    schema = (
        await session.execute(
            text(
                """
                SELECT pg_get_userbyid(namespace.nspowner) AS owner_role,
                       pg_has_role(current_user, namespace.nspowner, 'MEMBER') AS member_of_owner,
                       has_schema_privilege(current_user, 'public', 'USAGE') AS can_use,
                       has_schema_privilege(current_user, 'public', 'CREATE') AS can_create
                  FROM pg_namespace AS namespace
                 WHERE namespace.nspname = 'public'
                """
            )
        )
    ).mappings().one_or_none()
    if schema is None:
        violations.append("the application schema public is missing")
    else:
        if schema["owner_role"] == current_role or schema["member_of_owner"]:
            violations.append("runtime role owns or can assume the owner of schema public")
        if not schema["can_use"]:
            violations.append("runtime role lacks USAGE on schema public")
        if schema["can_create"]:
            violations.append("runtime role can CREATE objects in schema public")

    # A runtime identity must not own any application relation, not merely the
    # close-run tables. Ownership grants powers that ordinary REVOKE statements
    # cannot remove. Include indexes and sequences because they are schema
    # objects that can be altered or dropped by their owner.
    relation_rows = (
        await session.execute(
            text(
                """
                SELECT relation.relname AS object_name,
                       relation.relkind::text AS object_kind,
                       pg_get_userbyid(relation.relowner) AS owner_role,
                       pg_has_role(current_user, relation.relowner, 'MEMBER') AS member_of_owner
                  FROM pg_class AS relation
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = relation.relnamespace
                 WHERE namespace.nspname = 'public'
                   AND relation.relkind IN ('r', 'p', 'v', 'm', 'S', 'f', 'i', 'I')
                 ORDER BY relation.relname
                """
            )
        )
    ).mappings().all()
    for row in relation_rows:
        if row["owner_role"] == current_role or row["member_of_owner"]:
            violations.append(
                "runtime role owns or can assume the owner of public relation "
                + row["object_name"]
            )

    routine_rows = (
        await session.execute(
            text(
                """
                SELECT procedure.proname AS object_name,
                       pg_get_userbyid(procedure.proowner) AS owner_role,
                       pg_has_role(current_user, procedure.proowner, 'MEMBER') AS member_of_owner
                  FROM pg_proc AS procedure
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = procedure.pronamespace
                 WHERE namespace.nspname = 'public'
                 ORDER BY procedure.proname
                """
            )
        )
    ).mappings().all()
    for row in routine_rows:
        if row["owner_role"] == current_role or row["member_of_owner"]:
            violations.append(
                "runtime role owns or can assume the owner of public routine "
                + row["object_name"]
            )

    type_rows = (
        await session.execute(
            text(
                """
                SELECT type.typname AS object_name,
                       pg_get_userbyid(type.typowner) AS owner_role,
                       pg_has_role(current_user, type.typowner, 'MEMBER') AS member_of_owner
                  FROM pg_type AS type
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = type.typnamespace
                 WHERE namespace.nspname = 'public'
                 ORDER BY type.typname
                """
            )
        )
    ).mappings().all()
    for row in type_rows:
        if row["owner_role"] == current_role or row["member_of_owner"]:
            violations.append(
                "runtime role owns or can assume the owner of public type "
                + row["object_name"]
            )

    sequence_rows = (
        await session.execute(
            text(
                """
                SELECT relation.relname AS sequence_name,
                       has_sequence_privilege(current_user, relation.oid, 'USAGE') AS can_use,
                       has_sequence_privilege(current_user, relation.oid, 'SELECT') AS can_select,
                       has_sequence_privilege(current_user, relation.oid, 'UPDATE') AS can_update
                  FROM pg_class AS relation
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = relation.relnamespace
                 WHERE namespace.nspname = 'public'
                   AND relation.relkind = 'S'
                 ORDER BY relation.relname
                """
            )
        )
    ).mappings().all()
    for row in sequence_rows:
        if not row["can_use"] or not row["can_select"]:
            violations.append(
                "runtime role requires USAGE and SELECT on sequence " + row["sequence_name"]
            )
        if row["can_update"]:
            violations.append(
                "runtime role has UPDATE on sequence " + row["sequence_name"]
            )

    protected_rows = (
        await session.execute(
            text(
                """
                SELECT relation.relname AS table_name,
                       has_table_privilege(current_user, relation.oid, 'SELECT') AS can_select,
                       has_table_privilege(current_user, relation.oid, 'INSERT') AS can_insert,
                       has_table_privilege(current_user, relation.oid, 'UPDATE') AS can_update,
                       has_any_column_privilege(current_user, relation.oid, 'UPDATE')
                           AS can_update_any_column,
                       has_table_privilege(current_user, relation.oid, 'DELETE') AS can_delete,
                       has_table_privilege(current_user, relation.oid, 'TRUNCATE') AS can_truncate,
                       has_table_privilege(current_user, relation.oid, 'TRIGGER') AS can_create_trigger
                  FROM pg_class AS relation
                  JOIN pg_namespace AS namespace
                    ON namespace.oid = relation.relnamespace
                 WHERE namespace.nspname = 'public'
                   AND relation.relname IN (:runs_table, :events_table)
                   AND relation.relkind IN ('r', 'p')
                 ORDER BY relation.relname
                """
            ),
            {
                "runs_table": PROTECTED_TABLES[0],
                "events_table": PROTECTED_TABLES[1],
            },
        )
    ).mappings().all()

    found_tables = {row["table_name"] for row in protected_rows}
    missing_tables = set(PROTECTED_TABLES) - found_tables
    if missing_tables:
        violations.append(
            "protected close-run tables are missing: " + ", ".join(sorted(missing_tables))
        )

    for row in protected_rows:
        table_name = row["table_name"]
        if not row["can_select"] or not row["can_insert"]:
            violations.append(f"runtime role requires SELECT and INSERT on {table_name}")
        if (
            row["can_update"]
            or row["can_update_any_column"]
            or row["can_delete"]
            or row["can_truncate"]
            or row["can_create_trigger"]
        ):
            violations.append(
                f"runtime role has UPDATE, DELETE, TRUNCATE or TRIGGER privileges on {table_name}"
            )

    if violations:
        raise RuntimeDatabaseRoleError(
            "Unsafe PostgreSQL runtime role configuration: " + "; ".join(violations)
        )
