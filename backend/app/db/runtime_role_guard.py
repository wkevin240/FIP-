"""Fail closed when the API connects with database-owner privileges.

The API role may read and append close-run evidence, but must not own the
registers or rewrite/delete/truncate their immutable records. Schema changes
belong to the separate Alembic identity.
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
                       role.rolsuper,
                       role.rolbypassrls,
                       role.rolcreaterole,
                       role.rolcreatedb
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
    if role["rolsuper"]:
        violations.append("runtime role is a superuser")
    if role["rolbypassrls"]:
        violations.append("runtime role has BYPASSRLS")
    if role["rolcreaterole"] or role["rolcreatedb"]:
        violations.append("runtime role can create database roles or databases")

    schema = (
        await session.execute(
            text(
                """
                SELECT has_schema_privilege(current_user, 'public', 'USAGE') AS can_use,
                       has_schema_privilege(current_user, 'public', 'CREATE') AS can_create
                """
            )
        )
    ).mappings().one()
    if not schema["can_use"]:
        violations.append("runtime role lacks USAGE on schema public")
    if schema["can_create"]:
        violations.append("runtime role can CREATE objects in schema public")

    table_rows = (
        await session.execute(
            text(
                """
                SELECT relation.relname AS table_name,
                       pg_get_userbyid(relation.relowner) AS owner_role,
                       pg_has_role(current_user, relation.relowner, 'MEMBER') AS member_of_owner,
                       has_table_privilege(current_user, relation.oid, 'SELECT') AS can_select,
                       has_table_privilege(current_user, relation.oid, 'INSERT') AS can_insert,
                       has_table_privilege(current_user, relation.oid, 'UPDATE') AS can_update,
                       has_table_privilege(current_user, relation.oid, 'DELETE') AS can_delete,
                       has_table_privilege(current_user, relation.oid, 'TRUNCATE') AS can_truncate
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

    found_tables = {row["table_name"] for row in table_rows}
    missing_tables = set(PROTECTED_TABLES) - found_tables
    if missing_tables:
        violations.append(
            "protected close-run tables are missing: " + ", ".join(sorted(missing_tables))
        )

    for row in table_rows:
        table_name = row["table_name"]
        if row["owner_role"] == current_role or row["member_of_owner"]:
            violations.append(f"runtime role owns or is a member of the owner of {table_name}")
        if not row["can_select"] or not row["can_insert"]:
            violations.append(f"runtime role requires SELECT and INSERT on {table_name}")
        if row["can_update"] or row["can_delete"] or row["can_truncate"]:
            violations.append(f"runtime role has UPDATE, DELETE or TRUNCATE on {table_name}")

    if violations:
        raise RuntimeDatabaseRoleError(
            "Unsafe PostgreSQL runtime role configuration: " + "; ".join(violations)
        )
