"""Import mapped models so Alembic discovers the complete financial metadata."""

from app.models.organization import Organization
from app.models.user import User
from app.models.membership import OrganizationMembership
from app.models.role import Role
from app.models.permission import Permission
from app.models.audit.audit_log import AuditLog
from app.models.customer import Customer
from app.models.customer_invoice import CustomerInvoice, CustomerInvoiceStatus
from app.models.customer_invoice_journal_entry import CustomerInvoiceJournalEntry
from app.models.customer_invoice_journal_entry_void_event import CustomerInvoiceJournalEntryVoidEvent
from app.models.customer_receipt import CustomerReceipt
from app.models.customer_receipt_allocation import CustomerReceiptAllocation
from app.models.customer_receipt_allocation_reversal import CustomerReceiptAllocationReversal
from app.models.supplier import Supplier
from app.models.supplier_invoice import SupplierInvoice
from app.models.supplier_invoice_accounting_coding import (
    SupplierInvoiceAccountingCoding,
    SupplierInvoiceAccountingCodingLine,
)
from app.models.supplier_invoice_journal_draft import SupplierInvoiceJournalDraft
from app.models.supplier_invoice_journal_draft_void_event import SupplierInvoiceJournalDraftVoidEvent
from app.models.supplier_payment import (
    SupplierPayment,
    SupplierPaymentAllocation,
    SupplierPaymentReversal,
)
from app.models.supplier_payment_bank_reconciliation_event import (
    SupplierPaymentBankReconciliationEvent,
)
from app.models.supplier_payment_bank_reconciliation_ledger_link import (
    SupplierPaymentBankReconciliationLedgerLink,
)
from app.models.accounting.account import Account
from app.models.accounting.fiscal_year import FiscalYear
from app.models.accounting.fiscal_period import FiscalPeriod
from app.models.accounting.fiscal_period_close_run import FiscalPeriodCloseRun, FiscalPeriodCloseRunEvent
from app.models.accounting.journal_entry import JournalEntry, JournalEntryLine
from app.models.accounting.journal_entry_reversal_event import JournalEntryReversalEvent
from app.models.accounting.ledger_posting import LedgerPosting
from app.models.accounting.profitability_mapping import ProfitabilityAccountMapping
from app.models.accounting.balance_sheet_mapping import BalanceSheetAccountMapping
from app.models.treasury.bank_account import TreasuryBankAccount
from app.models.treasury.bank_transaction import BankTransaction
from app.models.treasury.bank_statement_import import BankStatementImport, BankStatementImportLine
from app.models.treasury.bank_reconciliation_event import BankReconciliationEvent
from app.models.treasury.bank_reconciliation_ledger_link import BankReconciliationLedgerLink

__all__ = [
    "Organization",
    "User",
    "OrganizationMembership",
    "Role",
    "Permission",
    "AuditLog",
    "Customer",
    "CustomerInvoice",
    "CustomerInvoiceStatus",
    "CustomerInvoiceJournalEntry",
    "CustomerInvoiceJournalEntryVoidEvent",
    "CustomerReceipt",
    "CustomerReceiptAllocation",
    "CustomerReceiptAllocationReversal",
    "Supplier",
    "SupplierInvoice",
    "SupplierInvoiceAccountingCoding",
    "SupplierInvoiceAccountingCodingLine",
    "SupplierInvoiceJournalDraft",
    "SupplierInvoiceJournalDraftVoidEvent",
    "SupplierPayment",
    "SupplierPaymentAllocation",
    "SupplierPaymentReversal",
    "SupplierPaymentBankReconciliationEvent",
    "SupplierPaymentBankReconciliationLedgerLink",
    "Account",
    "FiscalYear",
    "FiscalPeriod",
    "FiscalPeriodCloseRun",
    "FiscalPeriodCloseRunEvent",
    "JournalEntry",
    "JournalEntryLine",
    "JournalEntryReversalEvent",
    "LedgerPosting",
    "ProfitabilityAccountMapping",
    "BalanceSheetAccountMapping",
    "TreasuryBankAccount",
    "BankTransaction",
    "BankStatementImport",
    "BankStatementImportLine",
    "BankReconciliationEvent",
    "BankReconciliationLedgerLink",
]
