"""Small, explicit RBAC policy used by the API and application services."""

from app.core.enums.users import MembershipRole


class PermissionService:
    _ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
        MembershipRole.OWNER.value: frozenset({"*"}),
        MembershipRole.ADMIN.value: frozenset({"*"}),
        MembershipRole.ACCOUNTANT.value: frozenset({
            "account:create", "account:read", "account:update",
            "fiscal_year:create", "fiscal_year:read", "fiscal_year:update",
            "fiscal_period:create", "fiscal_period:read", "fiscal_period:update", "fiscal_period:create_close_run", "fiscal_period:read_close_run",
            "journal:create", "journal:read", "journal:update",
            "journal_entry:create", "journal_entry:read", "journal_entry:update", "journal_entry:post", "journal_entry:request_reversal",
            "ledger:read",
            "organization:read_financial_settings",
            "profitability_mapping:create", "profitability_mapping:read",
            "balance_sheet_mapping:create", "balance_sheet_mapping:read",
            "customer:create", "customer:read", "customer:update",
            "customer_invoice:create", "customer_invoice:read", "customer_invoice:update", "customer_invoice:issue",
            "customer_invoice:request_accounting_entry_void",
            "customer_receipt:create", "customer_receipt:read", "customer_receipt:allocate", "customer_receipt:reverse_allocation",
            "treasury_receipt_matching:read", "treasury_receipt_matching:propose",
            "treasury_receipt_matching:link_ledger",
            "treasury_bank_account:create", "treasury_bank_account:read",
            "bank_statement:import", "bank_statement:read",
            "supplier:create", "supplier:read", "supplier:update",
            "supplier_invoice:create", "supplier_invoice:read", "supplier_invoice:update",
            "supplier_invoice:approve", "supplier_invoice:cancel",
            "supplier_invoice:code_accounting", "supplier_invoice:read_accounting_coding",
            "supplier_invoice:request_journal_draft_void",
            "supplier_payment:create", "supplier_payment:read", "supplier_payment:allocate",
            "supplier_payment_reconciliation:read", "supplier_payment_reconciliation:propose",
            "supplier_payment_reconciliation:link_ledger",
        }),
        MembershipRole.MANAGER.value: frozenset({
            "account:read", "fiscal_year:read", "fiscal_period:read", "fiscal_period:read_close_run", "fiscal_period:decide_close_run",
            "journal:read", "journal_entry:read", "journal_entry:decide_reversal", "ledger:read",
            "organization:read_financial_settings",
            "profitability_mapping:read", "balance_sheet_mapping:read",
            "customer:read", "customer_invoice:read", "customer_invoice:decide_accounting_entry_void", "customer_receipt:read",
            "treasury_receipt_matching:read", "treasury_receipt_matching:decide",
            "treasury_receipt_matching:reverse", "treasury_bank_account:read", "bank_statement:read",
            "supplier:read", "supplier_invoice:read", "supplier_invoice:approve",
            "supplier_invoice:cancel", "supplier_invoice:read_accounting_coding",
            "supplier_invoice:decide_accounting_coding", "supplier_invoice:decide_journal_draft_void", "supplier_payment:read", "supplier_payment:reverse",
            "supplier_payment_reconciliation:read", "supplier_payment_reconciliation:decide",
            "supplier_payment_reconciliation:reverse",
        }),
        MembershipRole.USER.value: frozenset(),
        MembershipRole.AUDITOR.value: frozenset({
            "account:read", "fiscal_year:read", "fiscal_period:read", "fiscal_period:read_close_run",
            "journal:read", "journal_entry:read", "ledger:read",
            "organization:read_financial_settings",
            "profitability_mapping:read", "balance_sheet_mapping:read", "audit:read",
            "customer:read", "customer_invoice:read", "customer_receipt:read",
            "treasury_receipt_matching:read", "treasury_bank_account:read", "bank_statement:read",
            "supplier:read", "supplier_invoice:read", "supplier_invoice:read_accounting_coding", "supplier_payment:read",
            "supplier_payment_reconciliation:read",
        }),
    }

    @classmethod
    def role_allows(cls, role: str, permission: str, is_superuser: bool = False) -> bool:
        """Evaluate a permission while tolerating lowercase role values from identity context."""
        normalized_role = role.upper() if isinstance(role, str) else role
        allowed = cls._ROLE_PERMISSIONS.get(normalized_role, frozenset())
        return is_superuser or "*" in allowed or permission in allowed
