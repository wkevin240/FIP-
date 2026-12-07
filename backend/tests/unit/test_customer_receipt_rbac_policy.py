from app.services.permission_service import PermissionService


def test_accountant_can_record_and_allocate_customer_receipts():
    assert PermissionService.role_allows("ACCOUNTANT", "customer_receipt:create")
    assert PermissionService.role_allows("ACCOUNTANT", "customer_receipt:read")
    assert PermissionService.role_allows("ACCOUNTANT", "customer_receipt:allocate")
    assert PermissionService.role_allows("ACCOUNTANT", "customer_receipt:reverse_allocation")


def test_manager_and_auditor_are_read_only_for_customer_receipts():
    for role in ("MANAGER", "AUDITOR"):
        assert PermissionService.role_allows(role, "customer_receipt:read")
        assert not PermissionService.role_allows(role, "customer_receipt:create")
        assert not PermissionService.role_allows(role, "customer_receipt:allocate")
        assert not PermissionService.role_allows(role, "customer_receipt:reverse_allocation")
