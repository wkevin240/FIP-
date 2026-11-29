"""Import mapped models so Alembic discovers the complete accounting metadata."""

from app.models.organization import Organization
from app.models.user import User
from app.models.membership import OrganizationMembership
from app.models.role import Role
from app.models.permission import Permission
from app.models.audit.audit_log import AuditLog
from app.models.customer import Customer
from app.models.supplier import Supplier
from app.models.supplier_invoice import SupplierInvoice
from app.models.supplier_payment import (
    SupplierPayment,
    SupplierPaymentAllocation,
    SupplierPaymentReversal,
)
from app.models.accounting.account import Account
from app.models.accounting.fiscal_year import FiscalYear
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.journal_entry import JournalEntry, JournalEntryLine
from app.models.accounting.ledger_posting import LedgerPosting
from app.models.accounting.profitability_mapping import ProfitabilityAccountMapping
from app.models.accounting.balance_sheet_mapping import BalanceSheetAccountMapping

__all__ = [
    "Organization", "User", "OrganizationMembership", "Role", "Permission", "AuditLog", "Customer", "Supplier", "SupplierInvoice",
    "SupplierPayment", "SupplierPaymentAllocation", "SupplierPaymentReversal",
    "Account", "FiscalYear", "FiscalPeriod", "JournalEntry", "JournalEntryLine",
    "LedgerPosting", "ProfitabilityAccountMapping", "BalanceSheetAccountMapping",
]
