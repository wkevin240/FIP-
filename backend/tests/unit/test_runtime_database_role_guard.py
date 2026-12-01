"""Unit contracts for the PostgreSQL runtime identity guard."""

from collections import deque

import pytest

from app.db.runtime_role_guard import RuntimeDatabaseRoleError, assert_runtime_database_role


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def one_or_none(self):
        if not self._rows:
            return None
        assert len(self._rows) == 1
        return self._rows[0]

    def one(self):
        assert len(self._rows) == 1
        return self._rows[0]

    def all(self):
        return self._rows


class _Session:
    def __init__(self, results):
        self.results = deque(_Result(rows) for rows in results)

    async def execute(self, *_args, **_kwargs):
        assert self.results, "Unexpected database query in runtime-role guard"
        return self.results.popleft()


def _session(
    *,
    role=None,
    dangerous_memberships=None,
    database=None,
    schema=None,
    relations=None,
    routines=None,
    types=None,
    sequences=None,
    protected_tables=None,
):
    return _Session(
        [
            [
                role
                or {
                    "current_role": "fip_user",
                    "login_role": "fip_user",
                    "rolcanlogin": True,
                    "rolsuper": False,
                    "rolbypassrls": False,
                    "rolcreaterole": False,
                    "rolcreatedb": False,
                    "rolreplication": False,
                }
            ],
            dangerous_memberships or [],
            [
                database
                or {
                    "owner_role": "postgres",
                    "member_of_owner": False,
                    "can_create": False,
                }
            ],
            [
                schema
                or {
                    "owner_role": "pg_database_owner",
                    "member_of_owner": False,
                    "can_use": True,
                    "can_create": False,
                }
            ],
            relations
            if relations is not None
            else [
                {
                    "object_name": "fiscal_period_close_runs",
                    "object_kind": "r",
                    "owner_role": "fip_migrator",
                    "member_of_owner": False,
                },
                {
                    "object_name": "fiscal_period_close_run_events",
                    "object_kind": "r",
                    "owner_role": "fip_migrator",
                    "member_of_owner": False,
                },
                {
                    "object_name": "journal_entries",
                    "object_kind": "r",
                    "owner_role": "fip_migrator",
                    "member_of_owner": False,
                },
            ],
            routines or [],
            types or [],
            sequences or [],
            protected_tables
            if protected_tables is not None
            else [
                {
                    "table_name": "fiscal_period_close_runs",
                    "can_select": True,
                    "can_insert": True,
                    "can_update": False,
                    "can_update_any_column": False,
                    "can_delete": False,
                    "can_truncate": False,
                    "can_create_trigger": False,
                },
                {
                    "table_name": "fiscal_period_close_run_events",
                    "can_select": True,
                    "can_insert": True,
                    "can_update": False,
                    "can_update_any_column": False,
                    "can_delete": False,
                    "can_truncate": False,
                    "can_create_trigger": False,
                },
            ],
        ]
    )


@pytest.mark.asyncio
async def test_runtime_role_accepts_migrator_owned_schema_objects():
    await assert_runtime_database_role(_session(), expected_role="fip_user")


@pytest.mark.asyncio
async def test_runtime_role_rejects_membership_in_any_public_relation_owner():
    session = _session(
        relations=[
            {
                "object_name": "journal_entries",
                "object_kind": "r",
                "owner_role": "fip_migrator",
                "member_of_owner": True,
            }
        ]
    )

    with pytest.raises(RuntimeDatabaseRoleError, match="public relation journal_entries"):
        await assert_runtime_database_role(session, expected_role="fip_user")


@pytest.mark.asyncio
async def test_runtime_role_rejects_membership_in_privileged_roles():
    session = _session(
        dangerous_memberships=[{"rolname": "fip_security_admin"}],
    )

    with pytest.raises(RuntimeDatabaseRoleError, match="fip_security_admin"):
        await assert_runtime_database_role(session, expected_role="fip_user")


@pytest.mark.asyncio
async def test_runtime_role_rejects_database_owner_and_create_privilege():
    session = _session(
        database={
            "owner_role": "fip_migrator",
            "member_of_owner": True,
            "can_create": True,
        }
    )

    with pytest.raises(RuntimeDatabaseRoleError, match="current database owner role"):
        await assert_runtime_database_role(session, expected_role="fip_user")


@pytest.mark.asyncio
async def test_runtime_role_rejects_column_level_update_on_close_run_register():
    tables = _session().results[-1]._rows
    tables[0]["can_update_any_column"] = True
    session = _session(protected_tables=tables)

    with pytest.raises(RuntimeDatabaseRoleError, match="column-level UPDATE"):
        await assert_runtime_database_role(session, expected_role="fip_user")


@pytest.mark.asyncio
async def test_runtime_role_rejects_sequence_update_privilege():
    session = _session(
        sequences=[
            {
                "sequence_name": "journal_entries_id_seq",
                "can_use": True,
                "can_select": True,
                "can_update": True,
            }
        ]
    )

    with pytest.raises(RuntimeDatabaseRoleError, match="UPDATE on sequence"):
        await assert_runtime_database_role(session, expected_role="fip_user")


@pytest.mark.asyncio
async def test_runtime_role_rejects_replication_identity():
    session = _session(
        role={
            "current_role": "fip_user",
            "login_role": "fip_user",
            "rolcanlogin": True,
            "rolsuper": False,
            "rolbypassrls": False,
            "rolcreaterole": False,
            "rolcreatedb": False,
            "rolreplication": True,
        }
    )

    with pytest.raises(RuntimeDatabaseRoleError, match="replication privileges"):
        await assert_runtime_database_role(session, expected_role="fip_user")


@pytest.mark.asyncio
async def test_runtime_role_rejects_public_routine_owner_membership():
    session = _session(
        routines=[
            {
                "object_name": "fip_sensitive_function",
                "owner_role": "fip_migrator",
                "member_of_owner": True,
            }
        ]
    )

    with pytest.raises(RuntimeDatabaseRoleError, match="public routine fip_sensitive_function"):
        await assert_runtime_database_role(session, expected_role="fip_user")


@pytest.mark.asyncio
async def test_runtime_role_rejects_public_type_owner_membership():
    session = _session(
        types=[
            {
                "object_name": "journal_status",
                "owner_role": "fip_migrator",
                "member_of_owner": True,
            }
        ]
    )

    with pytest.raises(RuntimeDatabaseRoleError, match="public type journal_status"):
        await assert_runtime_database_role(session, expected_role="fip_user")


@pytest.mark.asyncio
async def test_runtime_role_rejects_public_schema_owner_membership():
    session = _session(
        schema={
            "owner_role": "fip_migrator",
            "member_of_owner": True,
            "can_use": True,
            "can_create": False,
        }
    )

    with pytest.raises(RuntimeDatabaseRoleError, match="owner of schema public"):
        await assert_runtime_database_role(session, expected_role="fip_user")
