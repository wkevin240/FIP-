# Supplier invoice to journal draft

## Purpose

This workflow converts an **approved supplier invoice** and its separately
**approved manual accounting coding** into one balanced JournalEntry in
DRAFT status. It does not post the journal and does not create a payment.

The API requires the caller to select both the approved coding version and the
fiscal period/date. FIP does not infer an accounting date from the invoice
date, and it does not move an invoice into a different period automatically.

## API

- POST /api/v1/supplier-invoices/{invoice_id}/accounting-journal-draft
  - Permission: journal_entry:create
  - Header: Idempotency-Key
  - Body: coding_id, fiscal_period_id, entry_date
- GET /api/v1/supplier-invoices/{invoice_id}/accounting-journal-draft
  - Permission: journal_entry:read

The idempotency key is tenant-scoped and bound to a canonical request hash.
Reusing it with a different invoice, coding, period or date returns a conflict.
A second journal draft for the same invoice is rejected.

## Journal construction

The service uses only accounts explicitly selected in the approved coding:

1. Each approved subtotal allocation becomes a debit line.
2. A non-zero tax component becomes a debit line on the tax-component account
   explicitly selected by the accountant. This is not a VAT-recoverability
   decision or a tax calculation.
3. The supplier-payable account receives one credit for the invoice total.

The subtotal allocations must equal the invoice subtotal exactly. The tax
component and payable line must match the approved coding snapshots. All
accounts must still be active and belong to the same organization. The
organization functional currency must be configured and must match the invoice
currency; foreign-currency posting and FX conversion are not supported.

The caller must select an OPEN fiscal period and an entry date within its
boundaries. The journal is created with status DRAFT. Existing
JournalEntryService.post remains the only posting path and enforces the
separate journal creator / poster rule.

## Database guarantees

Migration 20261130_0044 adds a tenant-scoped source link with composite
foreign keys to the invoice, approved coding and journal entry. The insert
trigger rechecks source status, currency, amount snapshots, actor segregation,
period status/date, account ownership/activity, and exact journal-line
correspondence.

After the link is created:

- The source link cannot be updated or deleted.
- Journal header fields cannot be rewritten; only the normal DRAFT → POSTED
  and POSTED → REVERSED status transitions are allowed.
- Journal lines cannot be inserted, changed or deleted.
- The source link and journal audit events are written in the same database
  transaction as draft creation.

## Explicit boundaries

- No OHADA/SYSCOHADA account mapping is inferred.
- No VAT amount, deductibility, recoverability or tax rate is calculated.
- No FX rate or conversion is applied.
- No supplier payable balance or ledger posting is created while the journal
  remains DRAFT.
- The generated draft is source-locked. A dedicated void/correction lifecycle
  is not part of this first increment; do not create a journal draft until the
  approved coding, fiscal period and entry date have been reviewed.
- CI fixtures prove database mechanics only. They do not validate real
  supplier invoices or the accounting treatment selected by an organization.


## Void, rejection and controlled replacement

A generated source-linked journal draft is not edited or deleted to correct it.
The correction workflow is an append-only maker-checker event stream:

- `VOID_REQUESTED`: an active ACCOUNTANT requests cancellation with a mandatory
  reason. The original draft creator cannot request its own void.
- `VOID_APPROVED`: an active MANAGER (or OWNER/ADMIN) approves the request.
  The decision maker must differ from both the draft creator and requester.
- `VOID_REJECTED`: an active MANAGER (or OWNER/ADMIN) rejects the request,
  with a mandatory reason. A rejected draft returns to the active state and may
  be submitted for a new request.

A pending request blocks posting. An approved void permanently blocks the
original journal from being posted; the original journal and source link remain
in place as historical evidence. A rejected request does not void the draft.
Events are immutable and contiguous per draft. The database enforces actor
segregation, tenant membership, role boundaries, request/decision ordering,
and the journal-row lock order used to serialize void decisions against posting.

Endpoints:

- `POST /api/v1/supplier-invoices/{invoice_id}/accounting-journal-draft/{draft_id}/void-request`
  - Permission: `supplier_invoice:request_journal_draft_void`
  - Body: non-blank `reason`
- `POST /api/v1/supplier-invoices/{invoice_id}/accounting-journal-draft/{draft_id}/void-decision`
  - Permission: `supplier_invoice:decide_journal_draft_void`
  - Body: `approve` and non-blank `reason`
- `GET /api/v1/supplier-invoices/{invoice_id}/accounting-journal-draft/{draft_id}/void-lifecycle`
  - Permission: `journal_entry:read`

After a `VOID_APPROVED` event, a replacement DRAFT may be generated from the
same still-approved invoice and coding using a **new Idempotency-Key**. The
previous draft and its journal remain immutable and visible in history. Only
one non-voided or unresolved draft version may exist for an invoice. The
database serializes replacement creation on the invoice row and rechecks the
latest event before accepting a new source link. The invoice-level GET endpoint
returns the latest draft version; use the lifecycle endpoint with a draft ID to
inspect an older version.

The journal remains in the existing `DRAFT` status after an approved void:
the append-only source lifecycle is the authoritative void state. Posting is
blocked by a database trigger while a void request is pending or approved.
This avoids introducing a new journal status into the shared ledger lifecycle.
The workflow does not delete a journal, create a reversal, create LedgerPosting
rows, or post a replacement automatically.

The PostgreSQL contract tests verify pending/approved posting blocks,
maker-checker rejection, immutable event history, and a replacement link after
approval. These tests exercise database guards; they do not claim that a
journal was posted or that a real supplier invoice was corrected.


## Posting through the general-ledger service

The source-linked journal remains a normal JournalEntry in DRAFT until a
separately authorized user invokes the existing journal-posting operation.
FIP does not post it as part of invoice approval, coding approval, draft
generation, or void rejection.

The posting path uses the shared JournalEntryService.post implementation:

- The journal creator cannot post their own draft.
- The selected fiscal period must still be open and contain the entry date.
- The journal lines must still balance.
- The database source-link guard rechecks that every linked account remains
  active and belongs to the invoice organization.
- A pending or approved void request blocks the DRAFT to POSTED transition
  in PostgreSQL. A rejected void request leaves the draft eligible for posting.
- The journal status change, one LedgerPosting per journal line, and the
  JOURNAL_ENTRY_POSTED audit event are committed in one transaction.
- A retry against an already-posted journal with its ledger rows present
  returns the existing posting result without adding duplicate ledger rows or
  duplicate posting audit events.

The PostgreSQL integration contract calls the production
SupplierInvoiceJournalDraftService and JournalEntryService. It verifies the
rejected-void path through persisted ledger rows and the audit hash chain,
and verifies that pending/approved void states are rejected by the posting
service with no ledger rows left behind. The fixtures are held inside an outer
rollback transaction; they are not production or seed data.

This contract proves the application/database lifecycle against PostgreSQL.
It does not validate the economic substance of a real invoice, the selected
account classification, tax deductibility, VAT recoverability, or any
OHADA/SYSCOHADA treatment.


## Authenticated HTTP contract

The PostgreSQL integration suite also drives the journal-draft and posting
workflow through the real FastAPI application using signed access tokens and
the normal tenant/permission dependencies. Only the database dependency is
overridden to keep the fixture inside an outer transaction that is rolled back
after the test.

The HTTP contract covers:

- unauthenticated reads are rejected with HTTP 401;
- a MANAGER cannot create a journal draft or post a journal without the
  corresponding ACCOUNTANT permission (HTTP 403);
- the journal creator cannot post their own draft (HTTP 403);
- the required Idempotency-Key header is enforced (HTTP 422);
- an exact create retry returns the same draft and journal, while reusing the
  key with a different request returns HTTP 409;
- a second organization cannot read the source-linked draft (HTTP 404);
- a pending void blocks posting (HTTP 409), while a manager's rejection permits
  the distinct posting actor to post;
- the journal read endpoint reports POSTED after the operation;
- repeating the HTTP posting request does not duplicate ledger rows or the
  JOURNAL_ENTRY_POSTED audit event.

The test inspects the persisted PostgreSQL LedgerPosting rows, exact debit and
credit totals, posted_by, event order, and adjacent AuditLog hash links. It
uses the existing disposable integration database and rolls back the outer
transaction. The invoice, coding, users, organization, accounts and period are
synthetic test fixtures only; this is not evidence from a real company's books
and does not establish accounting classification or tax treatment.


## Full invoice-to-ledger HTTP integration proof

The PostgreSQL integration suite includes a full source-to-ledger scenario through
the authenticated FastAPI application. Unlike the journal-only HTTP contract,
this scenario creates and approves the supplier invoice through the API, creates
the manual coding through the API, obtains an independent coding decision, then
creates and posts the source-linked journal through the existing endpoints.

The scenario verifies:

- invoice creation as DRAFT by an ACCOUNTANT;
- rejection of invoice self-approval and approval by a distinct MANAGER;
- coding creation with explicit payable, tax-component and subtotal-allocation
  accounts, using a tenant-scoped Idempotency-Key;
- rejection of coding self-approval and approval by a distinct reviewer;
- journal-draft creation from the approved invoice and coding, with an explicit
  OPEN period and entry date;
- posting through the shared accounting journal endpoint by a user distinct
  from the journal creator;
- a repeated posting request without duplicate ledger rows;
- persisted source-link identity, exact account IDs, debit/credit equality and
  ordered AuditLog events with adjacent hash-chain links.

The disposable organization, supplier, users, accounts and open fiscal period
are prepared as PostgreSQL integration fixtures. The supplier invoice and its
accounting coding are not inserted or approved directly in SQL in this
scenario: those lifecycle transitions are performed through the real HTTP
routes. Only get_db is overridden to bind the application to the outer
rollback-scoped PostgreSQL transaction; JWT verification, tenant resolution,
permission checks, route handlers and production services remain active.

This is an integration proof of the implemented workflow mechanics, not an
accounting opinion. The manually selected accounts are test fixtures, not
SYSCOHADA recommendations. The test does not establish tax treatment, VAT
recoverability, FX conversion, bank settlement, real-company posting accuracy
or production deployment readiness.
