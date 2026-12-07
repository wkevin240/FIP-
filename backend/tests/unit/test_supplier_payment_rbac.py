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



def test_supplier_payment_reconciliation_permissions_separate_proposal_from_decision():
    assert PermissionService.role_allows("ACCOUNTANT", "supplier_payment_reconciliation:read")
    assert PermissionService.role_allows("ACCOUNTANT", "supplier_payment_reconciliation:propose")
    assert not PermissionService.role_allows("ACCOUNTANT", "supplier_payment_reconciliation:decide")
    assert not PermissionService.role_allows("ACCOUNTANT", "supplier_payment_reconciliation:reverse")
    assert PermissionService.role_allows("ACCOUNTANT", "supplier_payment_reconciliation:link_ledger")

    assert PermissionService.role_allows("MANAGER", "supplier_payment_reconciliation:read")
    assert not PermissionService.role_allows("MANAGER", "supplier_payment_reconciliation:propose")
    assert PermissionService.role_allows("MANAGER", "supplier_payment_reconciliation:decide")
    assert PermissionService.role_allows("MANAGER", "supplier_payment_reconciliation:reverse")
    assert not PermissionService.role_allows("MANAGER", "supplier_payment_reconciliation:link_ledger")

    assert PermissionService.role_allows("AUDITOR", "supplier_payment_reconciliation:read")
    assert not PermissionService.role_allows("AUDITOR", "supplier_payment_reconciliation:propose")
    assert not PermissionService.role_allows("AUDITOR", "supplier_payment_reconciliation:decide")
    assert not PermissionService.role_allows("AUDITOR", "supplier_payment_reconciliation:reverse")
    assert not PermissionService.role_allows("AUDITOR", "supplier_payment_reconciliation:link_ledger")


def test_supplier_payment_reconciliation_routes_are_registered():
    from app.api.v1.router import api_router

    expected = {
        "/supplier-payments/{payment_id}/reconciliation/proposals",
        "/supplier-payments/{payment_id}/reconciliation/transactions/{bank_transaction_id}/proposals/{proposal_id}/confirm",
        "/supplier-payments/{payment_id}/reconciliation/transactions/{bank_transaction_id}/proposals/{proposal_id}/reject",
        "/supplier-payments/{payment_id}/reconciliation/transactions/{bank_transaction_id}/confirmations/{confirmation_event_id}/reversal",
        "/supplier-payments/{payment_id}/reconciliation/events",
        "/supplier-payments/{payment_id}/reconciliation/status",
        "/supplier-payments/{payment_id}/reconciliation/transactions/{bank_transaction_id}/confirmations/{confirmation_event_id}/ledger-links",
    }
    registered = {route.path for route in api_router.routes}
    assert expected.issubset(registered)
