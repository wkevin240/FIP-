# Customer receipts and invoice allocations

This increment adds a tenant-scoped record of a customer receipt, an immutable allocation of that receipt to an issued customer invoice, and a read model that exposes the invoice's allocated and outstanding amounts.

## Workflow

1. Record a receipt using a source receipt number, customer, date, currency and amount.
2. Allocate part or all of the receipt to an invoice belonging to the same customer.
3. Read the receipt to see its allocated amount, unapplied amount, derived allocation status and allocation history.
4. Read the invoice to see its allocated amount, outstanding amount and allocation status.
5. Reverse an erroneous allocation with a mandatory reason; the original allocation and reversal remain in the history.

The receipt number is unique within an organization. Allocation requests require an idempotency key. Repeating the same request with the same key returns the original allocation; reusing the key for a different request is rejected.

## Integrity boundaries

- Receipt and invoice lookups are organization-scoped.
- Composite foreign keys enforce the same organization and customer on the receipt, invoice and allocation.
- Only issued invoices can receive allocations.
- The issuer must differ from the invoice creator; the database enforces this boundary.
- Receipt and invoice currencies must match; no exchange rate is inferred.
- Decimal / NUMERIC(20,2) amounts are used throughout.
- Both receipt-level unapplied amount and invoice-level outstanding amount are protected by row locks in the service and a PostgreSQL trigger.
- Invoice allocation status is derived from persisted allocations; it is not accepted from API callers or stored as a second mutable status.
- Draft invoices return NOT_ISSUED with no outstanding balance. Issued invoices return UNALLOCATED, PARTIALLY_ALLOCATED or FULLY_ALLOCATED from their allocation total.
- Receipt source records, allocations, allocation reversals and issued invoice financial fields are append-only at the PostgreSQL boundary.
- An allocation can be fully reversed once by a different actor from the original allocator. A reversal stores the original allocation identity, amount, actor, timestamp and mandatory reason; it never edits or deletes the source allocation.
- Reversed allocations are excluded from receipt and invoice operational balance calculations, and the PostgreSQL allocation guard releases the corresponding capacity under the same receipt-then-invoice lock order.
- Receipt creation and allocation each append an audit event in the same database transaction.
- Receipt creation, allocation and allocation reversal are also guarded in PostgreSQL: the acting user and organization membership must both be active for the same tenant at insert time. The trigger share-locks both identity rows so concurrent deactivation cannot race a financial write.

## API

- POST /api/v1/customer-receipts records a receipt.
- GET /api/v1/customer-receipts lists tenant-scoped receipt summaries.
- GET /api/v1/customer-receipts/{receipt_id} returns the receipt, allocation totals and allocation history.
- POST /api/v1/customer-receipts/{receipt_id}/allocations allocates an amount to an issued invoice.
- POST /api/v1/customer-receipts/{receipt_id}/allocations/{allocation_id}/reversal records a full compensating reversal with a reason.
- GET /api/v1/customer-invoices and GET /api/v1/customer-invoices/{invoice_id} expose allocated amount, outstanding amount and allocation status.

Accountants can record and allocate receipts. Managers and auditors have read-only access.

## Explicit limitations

A receipt is a source document entered by an authorized user. FIP does not independently confirm that funds cleared a bank, reconcile the receipt to an imported bank transaction, or post a journal entry. Allocations update the operational receivable balance shown on the invoice read model; they do not by themselves create a ledger posting or prove that the receivable has been settled in accounting.

Inactive customers may still have historical issued invoices to settle, so receipt capture does not reject a customer solely because its master record is inactive.

This increment does not calculate taxes, infer OHADA accounts, validate tax treatment, or implement exchange differences. Foreign-currency invoices can only be allocated against receipts in the exact same currency. Receipt-level reversal and credit-note workflows are not yet implemented. Allocation reversal is full-only; partial reversal, reversal-of-reversal and allocation re-targeting are deliberately unsupported. A receipt remains an operator-entered source document, not independently verified bank evidence.
