from app.api.v1.router import api_router
from app.services.permission_service import PermissionService


def test_reconciliation_permissions_separate_proposal_from_decision():
    assert PermissionService.role_allows("ACCOUNTANT", "treasury_receipt_matching:propose")
    assert not PermissionService.role_allows("ACCOUNTANT", "treasury_receipt_matching:decide")
    assert not PermissionService.role_allows("ACCOUNTANT", "treasury_receipt_matching:reverse")

    assert PermissionService.role_allows("MANAGER", "treasury_receipt_matching:read")
    assert not PermissionService.role_allows("MANAGER", "treasury_receipt_matching:propose")
    assert PermissionService.role_allows("MANAGER", "treasury_receipt_matching:decide")
    assert PermissionService.role_allows("MANAGER", "treasury_receipt_matching:reverse")

    assert PermissionService.role_allows("AUDITOR", "treasury_receipt_matching:read")
    assert not PermissionService.role_allows("AUDITOR", "treasury_receipt_matching:propose")
    assert not PermissionService.role_allows("AUDITOR", "treasury_receipt_matching:decide")
    assert not PermissionService.role_allows("AUDITOR", "treasury_receipt_matching:reverse")


def test_owner_and_admin_keep_global_reconciliation_permissions():
    for role in ("OWNER", "ADMIN"):
        for permission in (
            "treasury_receipt_matching:read",
            "treasury_receipt_matching:propose",
            "treasury_receipt_matching:decide",
            "treasury_receipt_matching:reverse",
        ):
            assert PermissionService.role_allows(role, permission)


def test_customer_receipt_reconciliation_routes_are_registered():
    expected = {
        "/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/proposals",
        "/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/proposals/{proposal_id}/confirm",
        "/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/proposals/{proposal_id}/reject",
        "/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/confirmations/{confirmation_event_id}/reversal",
        "/treasury/bank-statements/accounts/{treasury_bank_account_id}/transactions/{transaction_id}/customer-reconciliation/events",
    }
    registered = {route.path for route in api_router.routes}
    assert expected.issubset(registered)
