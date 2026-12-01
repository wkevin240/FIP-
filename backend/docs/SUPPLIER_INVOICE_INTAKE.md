# Supplier invoice intake

FIP now has a tenant-scoped supplier-invoice intake boundary between supplier master data and future accounts-payable posting.

## Lifecycle

- `DRAFT`: invoice metadata and amounts can be edited.
- `APPROVED`: the captured invoice is approved for downstream AP processing; the record is no longer editable.
- `CANCELLED`: the invoice is withdrawn from the intake lifecycle and cannot be edited.

Approval and cancellation are explicit state transitions and are audited transactionally.

## Persistence invariants

- invoice numbers are unique per organization and supplier;
- supplier references are enforced by a composite `(organization_id, supplier_id)` foreign key;
- invoice date cannot be after due date;
- subtotal, tax amount and total amount cannot be negative;
- total amount must equal subtotal plus tax amount;
- the invoice status and provenance fields are persisted in PostgreSQL;
- mutations use row locking to serialize concurrent edits/transitions.

## Scope boundary

This module captures supplier invoice facts but does **not** post accounting entries, create payable balances, calculate taxes, select OHADA accounts, or determine statutory compliance. Those responsibilities require separate, verified domain rules and approval boundaries.

Amounts are stored as exact PostgreSQL `NUMERIC(20,2)` values. Currency is carried as a three-letter code and is not used here to infer tax treatment or exchange rates.

## Authorization

- accountants can create, read, update, approve and cancel supplier invoices;
- managers can read, approve and cancel;
- auditors can read only;
- unknown roles fail closed through the existing permission service.

## Currency-code contract

The API trims and uppercases currency codes before applying the exact three-character validation. Only three ASCII letters are accepted; the field is a currency identifier, not an exchange-rate or tax rule.

The PostgreSQL migration enforces the same canonical format with a PostgreSQL regular-expression check. The ORM metadata emits that dialect-specific check only for PostgreSQL, so SQLite-backed unit-test schema creation does not receive PostgreSQL's `~` operator. PostgreSQL remains the authoritative persistence boundary for this constraint.


## Supplier payments and invoice allocations

The supplier-payment register is an append-only record of payment instructions or
settlement evidence supplied by an operator. It is not, by itself, proof that a
bank has settled the payment and it does not create a journal entry.

### API

- `POST /api/v1/supplier-payments/` records a payment. An `Idempotency-Key`
  header is mandatory.
- `GET /api/v1/supplier-payments/{payment_id}` reads the payment and its
  effective allocation summary.
- `POST /api/v1/supplier-payments/{payment_id}/allocations` allocates part of
  the payment to an approved supplier invoice. An `Idempotency-Key` header
  is mandatory.
- `GET /api/v1/supplier-payments/{payment_id}/reconciliation` returns a
  read-only preview of candidate bank debits. It accepts an optional `limit`
  from 1 to 100 (default 20).
- `POST /api/v1/supplier-payments/{payment_id}/reverse` appends a reversal and
  requires an `Idempotency-Key` header (1–128 characters). The original payment
  creator cannot reverse their own payment.

### Persistence and concurrency invariants

- Payment references and idempotency keys are unique within an organization
  (payment references are additionally scoped to the supplier).
- Payment creation rechecks the idempotency key after acquiring the supplier row
  lock. Concurrent same-supplier retries with the same key return the original
  payment and do not append a second audit event; reuse with a different payload
  remains a conflict. A PostgreSQL integration test synchronizes two independent
  service sessions after both initial idempotency reads have observed no row,
  then verifies one persisted payment and one `SUPPLIER_PAYMENT_RECORDED`
  audit event.
- New supplier payments snapshot the supplier code and legal name while the
  supplier row is locked. PostgreSQL derives these fields in a BEFORE INSERT
  trigger rather than trusting caller-supplied identity values; the payment
  append-only guard prevents later edits. Historical payments keep both
  snapshot columns NULL and are not backfilled with guessed values.
- Payments, allocations and reversals are append-only. Corrections are made by
  reversing a payment and recording a new one; existing allocation rows are
  retained as history.
- A payment can only be recorded for an active supplier. An allocation must
  target an approved invoice belonging to that same supplier.
- Supplier, currency and date compatibility is checked before allocation.
- Payment allocations cannot exceed the payment amount or the invoice's
  remaining approved amount. PostgreSQL repeats these checks in a trigger that
  locks the payment and invoice rows, so concurrent allocations cannot
  over-allocate either side.
- An invoice with active payment allocations cannot be cancelled. A cancelled
  invoice cannot be returned to draft after allocation history exists.
- Reversing a payment makes its allocations ineffective for outstanding
  exposure without deleting or rewriting those allocations.
- Reversal idempotency keys are unique within an organization. An exact retry
  with the same payment and reason returns the current reversed payment state
  without appending a second audit event. Reusing the key with a different
  payment/reason, or attempting a second reversal with another key, returns
  HTTP 409. PostgreSQL requires a nonblank key on every new reversal insert.
  Existing historical reversal rows remain NULL rather than receiving
  fabricated keys; those rows cannot be replayed idempotently and remain
  protected by the one-reversal-per-payment constraint.
- Payment read and worklist responses expose `reversal_id`,
  `reversal_reason`, `reversed_by` and `reversed_at`. These fields are NULL when
  no reversal exists. The idempotency key is deliberately not returned by read
  endpoints; it is a request-deduplication token, not business evidence.
- Approved supplier-invoice exposure aging now reports the remaining amount
  after effective allocations, grouped by supplier and currency.

### Explicit scope boundary

This increment records and allocates supplier payments and supports a separately
controlled supplier-payment-to-bank-debit reconciliation. It does not post
supplier invoices or payments to the general ledger, initiate a bank transfer,
or claim that a recorded payment caused the bank debit. No tax rate, tax
treatment, OHADA account mapping or exchange rate is inferred here.


### Supplier payment worklist

`GET /api/v1/supplier-payments/` provides a tenant-scoped, read-only payment
register. It supports `supplier_id`, `status`, `payment_method`, inclusive
`start_date` / `end_date` filters, a page size from 1 to 100, and an opaque
`cursor`.

The worklist is ordered by `payment_date DESC, id DESC` and uses keyset
pagination. A cursor is bound to the organization and the complete filter
set; reusing it with another tenant or different filters is rejected. Cursor
version 2 also carries an HMAC-SHA256 signature derived from the configured
`SECRET_KEY`; the signature is checked before the payload is parsed, so a
client cannot alter the pagination position, tenant binding or filters. The
token is integrity-protected, not encrypted, and is not an authorization
credential. Unsigned version-1 cursors are rejected after this change; clients
must restart pagination from the first page when upgrading. Production must
use a strong, private `SECRET_KEY`. The detail and worklist responses expose the supplier code/name captured at
payment time when a snapshot exists. `supplier_identity_source` is
`PAYMENT_SNAPSHOT` for new rows and `CURRENT_SUPPLIER_MASTER` for historical
rows whose snapshot is NULL; this fallback is explicitly not represented as a
historical fact. No historical snapshot is fabricated. The responses retain the
same effective allocation semantics:

- `UNAPPLIED`: no allocations;
- `PARTIALLY_ALLOCATED`: allocations are positive but below the payment amount;
- `FULLY_ALLOCATED`: allocations equal the recorded payment amount;
- `REVERSED`: a reversal exists; effective allocated/unapplied amounts and
  allocation count are reported as zero while the reversal timestamp remains
  visible.

The list is derived in one SQL statement, including supplier identity,
allocation aggregates and reversal state. It does not create audit events,
change allocations, or imply that a bank transfer settled. It is an operational
register for the payment records already captured, not a bank reconciliation
result.

### Supplier payment bank-debit preview

The reconciliation read endpoint is a candidate preview, not a persisted
reconciliation. It considers only negative bank movements in the same tenant
and in bank accounts whose currency equals the payment currency. A movement is
returned when its absolute amount and operation date exactly match the payment,
or when its bank reference / external ID exactly matches the payment reference.
No date tolerance, amount tolerance, exchange rate, fuzzy reference matching or
cross-currency conversion is applied.

The preview reports `CANDIDATE_FOUND`, `AMBIGUOUS`,
`REFERENCE_CONFLICT`, `EVIDENCE_INCOMPLETE`, `NO_CANDIDATE` or
`NOT_APPLICABLE`. A cash, cheque, mobile-money or other non-bank-transfer
payment is `NOT_APPLICABLE`; a reversed payment is also `NOT_APPLICABLE`.

Each candidate now carries both statement-level and source-row provenance:
`source_import_id`, format version, whole-file SHA-256, original-file byte
availability, source line number, source-row SHA-256 and line status. The line is
joined to the bank transaction through its original import, tenant, transaction
ID and external ID. A candidate is `EVIDENCE_INCOMPLETE` unless the original
statement bytes are retained and the matching source line exists with status
`IMPORTED`. A file hash alone is not treated as proof of which row produced the
movement. This read model does not load the deferred original file bytes.

The preview endpoint is read-only and does not create a reconciliation
event, allocation, transfer or journal entry. It now also reports the latest
supplier-payment reconciliation state for each candidate. An unresolved
proposal returns `RECONCILIATION_PENDING`; a confirmed event returns
`ALREADY_RECONCILED`; a rejected or reversed event leaves the debit available
for a new review cycle. A preview is not a reservation and never claims bank
settlement.

### Supplier payment bank-reconciliation lifecycle

The append-only
`supplier_payment_bank_reconciliation_events` stream now supports proposal,
confirmation, rejection and reversal. Proposal requires one unambiguous
candidate with exact negative amount, operation date and account currency,
retained original statement bytes whose SHA-256 matches the import record, and
an `IMPORTED` source line whose row hash matches the bank transaction. The
evidence snapshot stores the payment identity snapshot and the source import /
line identifiers and hashes.

The bank-transaction row is the serialization root. The database trigger also
locks the supplier-payment row, validates tenant membership and source
provenance, enforces event sequence / predecessor links, and prevents an
active bank debit from being proposed for a second supplier payment or an
active payment from being reconciled to a second debit. Proposals may be
re-submitted only after the preceding cycle was rejected or reversed.

Only the accountant-side `supplier_payment_reconciliation:propose` permission
can create proposals. Managers hold the separate `decide` and `reverse`
permissions; the proposal actor cannot confirm or reject their own proposal,
and the confirmer cannot reverse that same confirmation. Auditors have
read-only history access. Every transition appends one hash-chained AuditLog
record in the same database transaction.

A supplier payment cannot be reversed while its latest reconciliation event
is `PROPOSED` or `CONFIRMED`. The reconciliation must first be rejected or
reversed. Conversely, a reconciliation reversal is append-only and does not
alter the original bank transaction, payment or allocation records.

The workflow does not create or link a general-ledger journal entry. Ledger
linking remains a separate step and must reference an existing verified
`POSTED` entry; this reconciliation is not proof that a transfer was initiated
or settled by the bank.

The keyset worklist contract is also exercised against PostgreSQL, not only
the SQLite-backed service workflow: the integration test inserts temporary
tenant-isolated supplier/payment/allocation rows, reads multiple pages and
filters through the production service, verifies reversal semantics, and
checks that the read does not append audit events. Its fixtures are removed
after the test.


### PostgreSQL concurrency proof for supplier bank reconciliation

The PostgreSQL integration suite now exercises both uniqueness dimensions with
independent SQLAlchemy sessions and distinct PostgreSQL backend process IDs:

- **One bank debit, two supplier payments:** the test holds the bank-transaction
  row lock, starts both proposal requests, verifies that both database sessions
  are waiting on PostgreSQL locks, then releases the lock. Exactly one proposal
  and one SUPPLIER_PAYMENT_BANK_MATCH_PROPOSED audit event may persist.
- **One supplier payment, two bank debits:** the first request performs the real
  candidate preview and pauses while retaining the payment row lock. A second
  imported debit is then committed and a second request is started against it.
  The test verifies that the second session is blocked on the payment row; after
  the first proposal commits, the second request must receive HTTP 409 before it
  can create another active event.

The tests inspect pg_stat_activity for actual lock waits rather than relying
only on task scheduling or sequential calls. They assert the persisted event
and audit counts, and remove all uniquely scoped fixture rows during cleanup.
They introduce no migration, seed, or persistent business data.


### Supplier payment reconciliation to posted ledger provenance

The supplier-payment bank-reconciliation lifecycle can now be linked to an
existing accounting journal entry after the bank-debit reconciliation has been
confirmed. This is a provenance operation; it does not create, edit or post a
journal entry.

#### API

- `POST /api/v1/supplier-payments/{payment_id}/reconciliation/transactions/{bank_transaction_id}/confirmations/{confirmation_event_id}/ledger-links`
  accepts `journal_entry_id` and `idempotency_key`.
- `GET` on the same path returns the append-only link history.

#### Link requirements

- The supplied event must be the latest active `CONFIRMED` event for the
  tenant-scoped bank debit and the specified supplier payment.
- The confirmer cannot create the ledger link. The link action has its own
  accountant permission; managers decide the reconciliation, and auditors
  retain read-only access.
- The payment, negative bank movement, mapped bank-account currency, operation
  date and absolute amount must still agree exactly.
- The retained statement bytes are re-hashed with SHA-256. The imported source
  line must still be `IMPORTED`, retain the same row hash and match the source
  row captured in the original proposal evidence.
- The journal entry must already be `POSTED`, have posted metadata, have a
  different creator and poster, and fall within its tenant-owned fiscal period
  on the bank transaction date.
- Every journal-entry line must have exactly one matching immutable
  `LedgerPosting`. The mapped bank ledger account must be credited exactly
  once for the supplier debit amount; total debits and credits must each equal
  that amount, and no other account may carry a credit in this payment entry.
- A journal entry cannot be linked to both a customer receipt reconciliation
  and a supplier payment reconciliation.
- A replacement link is permitted only after the previously linked journal
  entry is reversed. Link sequence and predecessor are retained.

PostgreSQL repeats the critical tenant, event-state, maker-checker, source-row,
journal-status, ledger-line and bank-credit invariants in a BEFORE INSERT
trigger. Link rows are append-only. Reversing the supplier bank reconciliation
is blocked while its latest linked journal entry remains `POSTED`; the journal
entry must be reversed first.

The link operation records the evidence snapshot and its SHA-256 digest in the
existing hash-chained AuditLog in the same transaction. It does not initiate a
bank transfer, assert bank settlement, infer a counterpart account, generate a
journal entry, apply an OHADA account mapping, calculate tax or convert
currency. The journal entry's counterpart accounts remain those already
approved and posted in Accounting.

A read-only status endpoint is available at
`GET /api/v1/supplier-payments/{payment_id}/reconciliation/status`. It reads
the payment, its latest reconciliation event, the associated bank transaction,
the latest ledger link and the linked journal-entry status in one SQL statement,
so concurrent decisions cannot be combined into a mixed read-committed snapshot.
It reports `NOT_APPLICABLE` for non-bank payment methods, plus `UNMATCHED`, `PROPOSAL_PENDING`, `REJECTED`,
`CONFIRMED_NOT_LINKED`, `LINKED_TO_POSTED_ENTRY`,
`LINKED_ENTRY_REVERSED` or `REVERSED`. Payment reversal is exposed separately
as `payment_reversed`; it is not conflated with bank-reconciliation status.
The endpoint is tenant-scoped and uses the existing
`supplier_payment_reconciliation:read` permission. It is read-only and does
not append AuditLog events.


### Cross-domain customer/supplier ledger-link exclusivity

The PostgreSQL integration suite also exercises the shared journal-entry claim
across Accounts Receivable and Accounts Payable. It prepares one already-POSTED,
balanced journal entry whose two bank-account lines satisfy the respective
customer-inflow and supplier-outflow link contracts, then starts the actual AR
and AP ledger-link services in independent PostgreSQL sessions.

A third session holds the journal_entries row lock while both link requests
start. The test inspects pg_stat_activity and pg_blocking_pids to prove that
both requests are waiting in the same journal-entry row-lock queue before
releasing it (one waiter can be queued behind the other).
Exactly one link and its corresponding AuditLog event may persist; the losing
domain must return HTTP 409. The final AuditLog hash chain is verified.

This is a concurrency/integrity test, not a claim that one real-world business
event can simultaneously represent a customer receipt and a supplier payment.
All fixtures are isolated to a generated test tenant and removed after the test.
The test proves the database serialization and cross-domain exclusivity
mechanism; it does not replace independent accounting review of the journal's
business substance.


## Organization functional currency prerequisite

Before any future supplier-invoice-to-journal automation, the organization must have a configured functional currency. See [Organization functional currency](ACCOUNTING_FUNCTIONAL_CURRENCY.md) for the one-time setup policy, authorization, PostgreSQL guards and migration behavior.

This setting does not post invoices or infer account mappings, tax treatment or exchange rates. Existing organizations with journal history remain unconfigured rather than receiving a guessed historical currency.



## Supplier invoice accounting coding proposal

The accounting-coding workflow records explicit account selections for an already
approved supplier invoice. It is a manual coding decision, not an automatic
OHADA account mapping and not a journal posting.

### API

- `POST /api/v1/supplier-invoices/{invoice_id}/accounting-coding` creates a
  versioned DRAFT coding and requires an `Idempotency-Key` header.
- `GET /api/v1/supplier-invoices/{invoice_id}/accounting-coding` returns the
  latest coding version.
- `POST /api/v1/supplier-invoices/{invoice_id}/accounting-coding/{coding_id}/approve`
  approves a DRAFT coding.
- `POST /api/v1/supplier-invoices/{invoice_id}/accounting-coding/{coding_id}/reject`
  rejects a DRAFT coding and requires a reason.

### Financial boundary

- Coding is available only for APPROVED invoices whose currency exactly equals
  the organization's configured functional currency. No FX conversion is
  attempted.
- The accountant explicitly selects the account used for the supplier payable,
  the debit allocations for the invoice subtotal, and—when the invoice has a
  non-zero tax component—the account to which that component is assigned.
- The subtotal allocations must equal the stored invoice subtotal exactly.
  The selected accounts must be active and tenant-owned. FIP does not yet validate
  account nature: the current `account_type` field is unconstrained free text, so
  the reviewer must verify that the selected payable, subtotal and tax-component
  accounts are appropriate. FIP does not decide whether the tax is deductible,
  recoverable or non-deductible, and does not calculate or validate a tax amount.
- No SYSCOHADA/OHADA account number is inferred. Account IDs must already exist
  in the same organization and be active. Account-type taxonomy is not inferred
  or normalized by this workflow.
- Coding creation is limited to the accountant permission. A manager or
  administrator makes the separate approval/rejection decision. The reviewer
  must differ from the invoice creator, invoice approver and coding creator.
- A rejected coding remains in history and a new version may be proposed.
  An active DRAFT or APPROVED version prevents another active proposal.
- PostgreSQL enforces tenant-scoped account/invoice references, active-account
  status, subtotal equality at transaction commit, maker-checker metadata,
  immutable decisions and immutable lines after decision. Audit events are
  appended in the same transaction as creation and decision.

**This workflow does not create a JournalEntry, LedgerPosting or payable
balance.** An APPROVED coding means only that the account allocation was
reviewed. The subsequent supplier-invoice-to-journal posting workflow remains
a separate, unimplemented step and must reuse the existing JournalEntryService.

### Coding-decision source locking

The PostgreSQL decision trigger rechecks the supplier and every selected account
when a DRAFT coding is approved or rejected. It takes FOR SHARE row locks on
the supplier and on the union of the payable, tax-component and debit-allocation
accounts, acquiring account locks in ascending account-ID order. A concurrent
deactivation therefore cannot commit between the active-state check and the
coding decision: the decision waits, then sees the committed inactive state and
is rejected. This is a database boundary as well as an application-service
check; direct SQL decisions receive the same protection.

The PostgreSQL integration suite exercises this race independently for the
supplier, payable account, tax-component account and debit-allocation account.
Each scenario uses separate PostgreSQL sessions, verifies an actual lock wait
through pg_stat_activity / pg_blocking_pids, commits the deactivation, and
requires the coding decision to fail while the coding remains DRAFT. The
committed fixture rows are removed from the disposable integration database
after each scenario.


### Rapprochement bancaire fournisseur et clôture de période

Les événements append-only de rapprochement d'un paiement fournisseur et
leurs liens vers une écriture déjà POSTED acquièrent maintenant le verrou de
la période fiscale correspondant à la date du mouvement bancaire avant les
verrous du mouvement et du paiement. Les triggers PostgreSQL de la migration
`20261201_0053` appliquent la même règle aux insertions SQL directes.

Les répétitions exactes d'événements ou de liens existants restent des lectures
idempotentes après clôture. Toute nouvelle proposition, décision, annulation
ou liaison dans une période configurée CLOSED est refusée. Cette garantie
concerne l'intégrité du processus de clôture ; elle ne prouve ni l'exécution
d'un virement ni le règlement bancaire du fournisseur.
