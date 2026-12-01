"""Pure policy tests for the PostgreSQL runtime preflight report."""

from copy import deepcopy

from app.db.runtime_role_preflight import build_runtime_preflight_report


def _inventory() -> dict:
    return {
        "expected_role": "fip_user",
        "role": {
            "database_name": "fip_db",
            "current_role": "fip_user",
            "session_role": "fip_user",
            "current_schema": "public",
            "server_version": "15.0",
            "rolcanlogin": True,
            "rolsuper": False,
            "rolbypassrls": False,
            "rolcreaterole": False,
            "rolcreatedb": False,
            "rolreplication": False,
            "can_connect": True,
        },
        "memberships": [],
        "database": {
            "database_name": "fip_db",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "can_create": False,
            "can_connect": True,
            "can_create_temp": True,
        },
        "schemas": [
            {
                "schema_name": "public",
                "owner_role": "pg_database_owner",
                "member_of_owner": False,
                "can_use": True,
                "can_create": False,
            }
        ],
        "relations": [
            {
                "schema_name": "public",
                "object_name": "fiscal_period_close_runs",
                "object_kind": "r",
                "owner_role": "fip_migrator",
                "member_of_owner": False,
                "can_truncate": False,
                "can_create_trigger": False,
            },
            {
                "schema_name": "public",
                "object_name": "fiscal_period_close_run_events",
                "object_kind": "r",
                "owner_role": "fip_migrator",
                "member_of_owner": False,
                "can_truncate": False,
                "can_create_trigger": False,
            },
        ],
        "sequences": [],
        "routines": [],
        "types": [],
        "extensions": [],
        "default_privileges": [],
        "protected_tables": [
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
    }


def test_clean_runtime_inventory_passes_without_mutating_or_provisioning() -> None:
    report = build_runtime_preflight_report(_inventory())

    assert report["status"] == "PASS"
    assert report["summary"]["critical"] == 0
    assert report["summary"]["warnings"] == 0
    assert report["database"]["current_role"] == "fip_user"
    assert report["findings"] == []


def test_preflight_fails_for_owner_membership_or_create_in_any_non_system_schema() -> None:
    inventory = _inventory()
    inventory["schemas"].append(
        {
            "schema_name": "reporting",
            "owner_role": "fip_migrator",
            "member_of_owner": True,
            "can_use": True,
            "can_create": True,
        }
    )

    report = build_runtime_preflight_report(inventory)
    codes = {finding["code"] for finding in report["findings"]}

    assert report["status"] == "FAIL"
    assert "SCHEMA_OWNER_ACCESS" in codes
    assert "SCHEMA_CREATE_PRIVILEGE" in codes


def test_preflight_fails_for_relation_trigger_truncate_and_sequence_update_rights() -> None:
    inventory = _inventory()
    inventory["relations"][0]["can_truncate"] = True
    inventory["relations"][1]["can_create_trigger"] = True
    inventory["sequences"].append(
        {
            "schema_name": "public",
            "sequence_name": "journal_entries_id_seq",
            "owner_role": "fip_migrator",
            "can_use": True,
            "can_select": True,
            "can_update": True,
        }
    )

    report = build_runtime_preflight_report(inventory)
    codes = {finding["code"] for finding in report["findings"]}

    assert report["status"] == "FAIL"
    assert "RELATION_TRUNCATE_PRIVILEGE" in codes
    assert "RELATION_TRIGGER_PRIVILEGE" in codes
    assert "SEQUENCE_UPDATE_PRIVILEGE" in codes


def test_preflight_fails_for_dangerous_default_acl_and_close_run_mutation_grant() -> None:
    inventory = _inventory()
    inventory["default_privileges"].append(
        {
            "schema_name": "public",
            "object_type": "S",
            "owner_role": "fip_migrator",
            "grantee": "fip_user",
            "privilege_type": "UPDATE",
            "is_grantable": False,
        }
    )
    inventory["protected_tables"][0]["can_update_any_column"] = True

    report = build_runtime_preflight_report(inventory)
    codes = {finding["code"] for finding in report["findings"]}

    assert report["status"] == "FAIL"
    assert "DANGEROUS_DEFAULT_PRIVILEGE" in codes
    assert "CLOSE_RUN_MUTATION_PRIVILEGE" in codes


def test_executable_security_definer_routine_is_reported_for_manual_review() -> None:
    inventory = _inventory()
    inventory["routines"].append(
        {
            "schema_name": "public",
            "routine_name": "reviewed_helper",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": True,
            "executable_by_runtime": True,
            "proconfig": ["search_path=pg_catalog, public"],
            "return_type": "integer",
        }
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "PASS_WITH_WARNINGS"
    assert report["summary"]["critical"] == 0
    assert report["summary"]["warnings"] == 1
    assert report["findings"][0]["code"] == "SECURITY_DEFINER_EXECUTABLE"


def test_security_definer_without_fixed_search_path_is_critical() -> None:
    inventory = _inventory()
    inventory["routines"].append(
        {
            "schema_name": "public",
            "routine_name": "unfixed_helper",
            "owner_role": "fip_migrator",
            "member_of_owner": False,
            "security_definer": True,
            "executable_by_runtime": True,
            "proconfig": None,
            "return_type": "integer",
        }
    )

    report = build_runtime_preflight_report(inventory)

    assert report["status"] == "FAIL"
    assert report["findings"][0]["severity"] == "critical"


def test_preflight_fails_when_role_identity_or_required_close_run_table_is_wrong() -> None:
    inventory = _inventory()
    inventory["role"]["session_role"] = "fip_migrator"
    inventory["protected_tables"].pop()

    report = build_runtime_preflight_report(inventory)
    codes = {finding["code"] for finding in report["findings"]}

    assert report["status"] == "FAIL"
    assert "ROLE_SWITCHING" in codes
    assert "CLOSE_RUN_TABLE_MISSING" in codes
