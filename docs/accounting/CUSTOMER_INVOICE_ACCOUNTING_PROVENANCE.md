# Customer invoice accounting provenance

## API

- `POST /api/v1/customer-invoices/{invoice_id}/accounting-entry` creates or returns the source-linked recognition journal.
- `GET /api/v1/customer-invoices/{invoice_id}/accounting-entry` retrieves the journal through its persisted source relation.

The write route requires `journal_entry:create`; the read route requires `journal_entry:read`.

## Preconditions and mapping

- The invoice must be `ISSUED`.
- The organization must have a configured functional currency, and the invoice currency must match it. Foreign-currency recognition is not inferred or converted.
- The invoice creator and issuer cannot create the accounting journal.
- Receivable, revenue and (when tax is positive) tax-component accounts are supplied explicitly. They must be distinct, active and owned by the same organization.
- The accounting date is the invoice date and the selected fiscal period must be open and contain that date.
- The journal remains `DRAFT`; posting is performed later through the shared Accounting journal-posting service by a different user.

No account mapping, revenue-recognition rule, tax classification, VAT recoverability decision, OHADA or SYSCOHADA treatment is inferred by this feature.

## Transaction and idempotency

Journal creation, its `JOURNAL_ENTRY_CREATED` audit record, the source-link row and the `CUSTOMER_INVOICE_ACCOUNTING_ENTRY_LINKED` audit record share one database transaction. The shared `JournalEntryService.create` accepts `commit=False` for this caller so a failed provenance insert cannot leave an unlinked journal behind.

The idempotency key is deterministic per invoice version: `customer-invoice:{invoice_id}:recognition:v{version}`. The persisted request hash covers the complete journal request, including the selected period, accounts, date and line amounts. Repeating the same request for the active version returns the same journal. A different mapping for an active version returns HTTP 409.

The relation is tenant-scoped with composite foreign keys and unique constraints. PostgreSQL validates the issued invoice, functional currency, actor segregation, journal metadata, exact line count, exact account IDs and exact debit/credit amounts before accepting the link.

## Immutability and lifecycle

- The source-link record is append-only.
- The linked invoice's financial/source fields cannot be changed.
- Linked journal metadata and lines cannot be edited.
- The normal `DRAFT → POSTED → REVERSED` journal lifecycle remains available. Posting rechecks linked account activity under share locks.
- Source links are immutable and versioned per issued invoice. Version 1 is created first; a later version is permitted only after the prior DRAFT journal receives an independently approved void.
- A void request is allowed only while the linked journal is DRAFT. The requester must differ from the journal creator; the decision maker must differ from both the creator and requester.
- A pending or approved void blocks posting at the PostgreSQL journal-status trigger. A rejected request restores the original DRAFT's ability to be posted.
- After approval, a different accountant must create the replacement version; that actor must differ from the prior journal creator, void requester and decision maker. The previous link and events remain immutable.
- This workflow does not void POSTED journals. A POSTED journal follows the existing reversal process; an automated AR replacement after reversal is deliberately not inferred and remains a separate controlled workflow.

No historical source links are backfilled from invoice numbers, journal descriptions or idempotency-key conventions. An existing unlinked journal can only be linked by a new request when its deterministic journal request hash and creator match exactly; otherwise the service returns a conflict for controlled investigation.

## Period-close controls

The read-only checklist now includes:

- `ISSUED_CUSTOMER_INVOICES_WITHOUT_POSTED_JOURNAL`
- `ISSUED_CUSTOMER_INVOICES_POSTED_OUTSIDE_PERIOD`

Both are `REVIEW` items and do not block the existing ledger close gate. The source relation and current journal status are used; no accounting cut-off or adjustment is inferred.

## Evidence boundary

The PostgreSQL integration contract uses disposable organizations, users, accounts, periods and invoices inside an outer transaction that is rolled back. It verifies the API, database constraints, audit chain, idempotency, journal posting and ledger-link mechanics. It does not verify a real company's account classification, tax treatment or compliance with OHADA/SYSCOHADA.


## AR journal-draft void and replacement API

For a specific source-linked journal version:

- `POST /api/v1/customer-invoices/{invoice_id}/accounting-entry/{journal_entry_id}/void-request` records a reasoned request.
- `POST /api/v1/customer-invoices/{invoice_id}/accounting-entry/{journal_entry_id}/void-decision` records an independent approval or rejection.
- `GET /api/v1/customer-invoices/{invoice_id}/accounting-entry/{journal_entry_id}/void-lifecycle` returns the immutable event history.

The request permission is `customer_invoice:request_accounting_entry_void` (ACCOUNTANT); the decision permission is `customer_invoice:decide_accounting_entry_void` (MANAGER). OWNER/ADMIN retain their existing wildcard permissions. PostgreSQL independently enforces actor status, organization membership, role, separation of duties, event sequence and append-only behavior.

An approved void does not delete or mutate the old journal. A new POST to the accounting-entry endpoint creates the next source-link version with a new journal idempotency key. The new creator must differ from the prior version's creator, requester and decision maker. The original DRAFT remains permanently unpostable. Rejected voids keep the current version active.

The PostgreSQL integration contract exercises both rejection followed by posting and approval followed by replacement/posting. All fixture records are created inside an outer transaction and rolled back.
