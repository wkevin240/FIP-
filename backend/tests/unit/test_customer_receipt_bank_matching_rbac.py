from app.services.permission_service import PermissionService


def test_finance_read_roles_can_preview_customer_receipt_bank_matches():
    for role in ("ACCOUNTANT", "MANAGER", "AUDITOR"):
        assert PermissionService.role_allows(role, "treasury_receipt_matching:read")


def test_basic_user_cannot_preview_customer_receipt_bank_matches():
    assert not PermissionService.role_allows("USER", "treasury_receipt_matching:read")


def test_owner_and_admin_keep_global_matching_access():
    assert PermissionService.role_allows("OWNER", "treasury_receipt_matching:read")
    assert PermissionService.role_allows("ADMIN", "treasury_receipt_matching:read")
