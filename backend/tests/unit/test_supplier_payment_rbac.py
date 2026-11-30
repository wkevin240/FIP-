from app.core.enums.users import MembershipRole
from app.services.permission_service import PermissionService


def test_supplier_payment_permissions_preserve_maker_checker_boundary():
    assert PermissionService.role_allows(MembershipRole.ACCOUNTANT.value, "supplier_payment:create")
    assert PermissionService.role_allows(MembershipRole.ACCOUNTANT.value, "supplier_payment:allocate")
    assert not PermissionService.role_allows(MembershipRole.ACCOUNTANT.value, "supplier_payment:reverse")
    assert PermissionService.role_allows(MembershipRole.MANAGER.value, "supplier_payment:read")
    assert PermissionService.role_allows(MembershipRole.MANAGER.value, "supplier_payment:reverse")
    assert not PermissionService.role_allows(MembershipRole.MANAGER.value, "supplier_payment:create")
    assert PermissionService.role_allows(MembershipRole.AUDITOR.value, "supplier_payment:read")
    assert not PermissionService.role_allows(MembershipRole.AUDITOR.value, "supplier_payment:allocate")
