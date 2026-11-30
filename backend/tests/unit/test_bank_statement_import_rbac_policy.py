from app.services.permission_service import PermissionService


def test_accountant_can_register_bank_accounts_and_import_statements():
    assert PermissionService.role_allows("ACCOUNTANT", "treasury_bank_account:create")
    assert PermissionService.role_allows("ACCOUNTANT", "treasury_bank_account:read")
    assert PermissionService.role_allows("ACCOUNTANT", "bank_statement:import")
    assert PermissionService.role_allows("ACCOUNTANT", "bank_statement:read")


def test_manager_and_auditor_can_read_but_cannot_change_treasury_sources():
    for role in ("MANAGER", "AUDITOR"):
        assert PermissionService.role_allows(role, "treasury_bank_account:read")
        assert PermissionService.role_allows(role, "bank_statement:read")
        assert not PermissionService.role_allows(role, "treasury_bank_account:create")
        assert not PermissionService.role_allows(role, "bank_statement:import")


def test_regular_user_cannot_access_treasury_statement_permissions():
    for permission in (
        "treasury_bank_account:create",
        "treasury_bank_account:read",
        "bank_statement:import",
        "bank_statement:read",
    ):
        assert not PermissionService.role_allows("USER", permission)
