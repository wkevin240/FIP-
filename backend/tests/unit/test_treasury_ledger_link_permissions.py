from app.services.permission_service import PermissionService


def test_only_accounting_operators_can_create_reconciliation_ledger_links():
    permission = "treasury_receipt_matching:link_ledger"

    assert PermissionService.role_allows("ACCOUNTANT", permission) is True
    assert PermissionService.role_allows("OWNER", permission) is True
    assert PermissionService.role_allows("ADMIN", permission) is True
    assert PermissionService.role_allows("MANAGER", permission) is False
    assert PermissionService.role_allows("AUDITOR", permission) is False
    assert PermissionService.role_allows("USER", permission) is False


def test_superuser_can_create_reconciliation_ledger_links():
    assert (
        PermissionService.role_allows(
            "AUDITOR",
            "treasury_receipt_matching:link_ledger",
            is_superuser=True,
        )
        is True
    )
