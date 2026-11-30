from app.core.enums.users import MembershipRole
from app.services.permission_service import PermissionService


READ_PERMISSION = "organization:read_financial_settings"
CONFIGURE_PERMISSION = "organization:configure_financial_settings"


def test_accounting_roles_can_read_but_not_configure_functional_currency() -> None:
    for role in (
        MembershipRole.ACCOUNTANT.value,
        MembershipRole.MANAGER.value,
        MembershipRole.AUDITOR.value,
    ):
        assert PermissionService.role_allows(role, READ_PERMISSION)
        assert not PermissionService.role_allows(role, CONFIGURE_PERMISSION)


def test_only_owner_and_admin_administrative_override_can_configure_currency() -> None:
    for role in (MembershipRole.OWNER.value, MembershipRole.ADMIN.value):
        assert PermissionService.role_allows(role, READ_PERMISSION)
        assert PermissionService.role_allows(role, CONFIGURE_PERMISSION)


def test_regular_user_and_unknown_role_cannot_read_or_configure_currency() -> None:
    for role in (MembershipRole.USER.value, "UNKNOWN_ROLE"):
        assert not PermissionService.role_allows(role, READ_PERMISSION)
        assert not PermissionService.role_allows(role, CONFIGURE_PERMISSION)
