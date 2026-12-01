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

The idempotency key is deterministic per invoice. The persisted request hash covers the complete journal request, including the selected period, accounts, date and line amounts. Repeating the same request returns the same journal. A different mapping for an invoice that already has a source link returns HTTP 409.

The relation is tenant-scoped with composite foreign keys and unique constraints. PostgreSQL validates the issued invoice, functional currency, actor segregation, journal metadata, exact line count, exact account IDs and exact debit/credit amounts before accepting the link.

## Immutability and lifecycle

- The source-link record is append-only.
- The linked invoice's financial/source fields cannot be changed.
- Linked journal metadata and lines cannot be edited.
- The normal `DRAFT → POSTED → REVERSED` journal lifecycle remains available. Posting rechecks linked account activity under share locks.
- One source link is allowed per issued customer invoice in this first increment. There is no AR journal-draft void/replacement workflow yet. If the linked journal is reversed, the source relation remains as historical provenance and the period-close checklist reports that the invoice no longer has a currently POSTED linked journal.

No historical source links are backfilled from invoice numbers, journal descriptions or idempotency-key conventions. An existing unlinked journal can only be linked by a new request when its deterministic journal request hash and creator match exactly; otherwise the service returns a conflict for controlled investigation.

## Period-close controls

The read-only checklist now includes:

- `ISSUED_CUSTOMER_INVOICES_WITHOUT_POSTED_JOURNAL`
- `ISSUED_CUSTOMER_INVOICES_POSTED_OUTSIDE_PERIOD`

Both are `REVIEW` items and do not block the existing ledger close gate. The source relation and current journal status are used; no accounting cut-off or adjustment is inferred.

## Evidence boundary

The PostgreSQL integration contract uses disposable organizations, users, accounts, periods and invoices inside an outer transaction that is rolled back. It verifies the API, database constraints, audit chain, idempotency, journal posting and ledger-link mechanics. It does not verify a real company's account classification, tax treatment or compliance with OHADA/SYSCOHADA.
