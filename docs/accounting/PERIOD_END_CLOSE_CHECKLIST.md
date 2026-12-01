# Period-end close checklist — v4

## API

`GET /api/v1/accounting/fiscal-periods/{period_id}/close-checklist`

Permission: `fiscal_period:close`.

The endpoint is read-only. It does not create a close run, mutate invoices, post journals, append audit events, or change the fiscal-period status. It is available only while the selected period is OPEN, matching the existing close-readiness contract.

## Result semantics

The response separates two concepts:

- `ledger_gate_passed`: the existing technical conditions enforced by `close_period` are satisfied.
- `review_required`: at least one Accounts Receivable, Accounts Payable or Treasury review item needs human attention.

Each check reports its code, scope, severity, count, pass state, whether it blocks the existing close operation, and supporting details.

### Hard blockers

These are the controls already enforced by the period-close service:

1. No DRAFT journal entry remains in the selected period.
2. Posted journal lines reconcile one-to-one with immutable ledger postings.
3. The selected period trial balance is balanced.

The checklist exposes these controls; it does not replace them.

### Accounts Receivable review items

The AR extension reports source-document and receipt-allocation states whose dates fall inclusively within the selected period:

- `DRAFT_CUSTOMER_INVOICES`: customer invoices dated in the period that remain DRAFT and have not been issued.
- `CUSTOMER_RECEIPTS_WITH_UNAPPLIED_BALANCE`: receipts dated in the period whose recorded amount exceeds the sum of active allocations. An allocation with an append-only reversal is excluded from the active sum.

The second check counts receipts, not money. It does not aggregate across currencies and does not assume that every unapplied amount is an error: it may represent a customer advance, a partial allocation, or work awaiting allocation. These items require review and do not block the existing close operation.

FIP now uses the dedicated immutable `customer_invoice_journal_entries` relation for customer-invoice accounting provenance. The checklist reports two additional source-linked controls:

- `ISSUED_CUSTOMER_INVOICES_WITHOUT_POSTED_JOURNAL`: issued invoices dated in the selected period with no linked journal currently in POSTED status. A DRAFT or REVERSED linked journal does not satisfy the control.
- `ISSUED_CUSTOMER_INVOICES_POSTED_OUTSIDE_PERIOD`: issued invoices dated in the selected period whose linked POSTED journal is not in the selected fiscal period or whose entry date falls outside its dates.

These are REVIEW-only counts. The source relation is tenant-scoped, records the explicitly selected receivable/revenue/tax accounts and is immutable. The journal lines and invoice source fields are frozen after linkage; the journal may still follow the normal DRAFT → POSTED → REVERSED lifecycle. This provides traceability for the invoice-recognition journal, but it does not validate the economic or regulatory correctness of the selected accounts.

### Accounts Payable review items

The first operational extension reports supplier invoices whose invoice date falls inclusively within the selected period:

- `DRAFT_SUPPLIER_INVOICES`: invoices still awaiting approval.
- `APPROVED_SUPPLIER_INVOICES_WITHOUT_POSTED_JOURNAL`: approved invoices with no source-linked journal in POSTED status.
- `APPROVED_SUPPLIER_INVOICES_POSTED_OUTSIDE_PERIOD`: approved invoices with a source-linked POSTED journal, but no such journal whose fiscal period and entry date both fall inside the selected period.

The source-link check uses `supplier_invoice_journal_drafts` and the linked `JournalEntry` status. A DRAFT, REVERSED, missing, or voided source-linked journal does not count as a posted journal.

### Treasury review items

The Treasury extension evaluates imported bank movements whose transaction date falls inclusively within the selected period:

- `BANK_TRANSACTIONS_WITHOUT_ACTIVE_CONFIRMED_MATCH`: movements for which neither the customer-receipt nor supplier-payment reconciliation stream has a latest event of `CONFIRMED`. No event, `PROPOSED`, `REJECTED`, and `REVERSED` latest states remain review exceptions.
- `CONFIRMED_BANK_MATCHES_WITHOUT_POSTED_LEDGER_LINK`: movements with a latest `CONFIRMED` reconciliation event in either supported stream but no linked journal currently in `POSTED` status. A link to a `DRAFT` or `REVERSED` journal does not satisfy this check.

These checks are based on the append-only reconciliation event histories and their corresponding ledger-link tables. Counts are movements, not amounts; the checklist does not aggregate or compare different bank-account currencies.

## Important operating boundary

AR, AP and Treasury checks have severity `REVIEW` and `blocks_close=false` in v3. They set `review_required=true`, but do not change `ledger_gate_passed` and do not prevent the existing close endpoint from closing a period whose ledger hard gates pass.

This is deliberate. The repository does not yet define a formally approved accounting policy that makes every invoice-date or bank-reconciliation exception a close blocker. In particular, the endpoint does not infer an accrual, a cut-off adjustment, an accounting date, or a tax treatment. A finance reviewer must investigate the reported exceptions.

The checklist is calculated on demand and is not a persisted sign-off. The selected period, general-ledger controls, AP counts and Treasury counts are now returned by one SQL statement. Under PostgreSQL READ COMMITTED, all tables referenced by that statement are evaluated against the same statement snapshot, so concurrent commits cannot make different checklist sections observe different database snapshots. This is statement-level consistency only: it does not lock the period or prevent new activity after the query completes. Re-run the checklist before acting on review items. The close endpoint re-evaluates its existing hard ledger controls at the time of closing; it does not require a review acknowledgement in this version.

## Not covered yet

This is an AR/AP/Treasury-aware increment, not a complete period-end close process. It does not yet assess:

- a controlled AR journal-draft void/replacement lifecycle after a linked journal is reversed;
- bank-match journal links whose posting period differs from the bank movement period;
- payroll, fixed assets, inventory, tax declarations, accruals, provisions, or FX revaluation;
- independent review approval or a durable close-run snapshot.

These controls must be added only when their source records and decision semantics are sufficiently defined. No OHADA/SYSCOHADA or Cameroon tax rule is inferred by this checklist.

## Evidence boundary

Automated fixtures can prove query scoping and status mechanics only. They do not establish that an organization's invoices are complete, that a selected account is correct, or that the financial statements comply with OHADA or national tax law.


## Snapshot consistency

The checklist query deliberately keeps the period row, journal/ledger reconciliation, trial-balance totals, AR invoice-to-journal provenance and receipt-allocation checks, supplier-invoice exceptions and both Treasury event streams in one `SELECT`. The PostgreSQL integration contract asserts that one call emits exactly one `SELECT`. This gives the response one statement snapshot without changing the existing close-period transaction or claiming a durable close-run snapshot.


## Pending posted-journal reversals

The checklist now includes `PENDING_JOURNAL_REVERSAL_REQUESTS` as a GENERAL_LEDGER BLOCKER. A posted journal with a latest reversal event of `REVERSAL_REQUESTED` cannot be left unresolved at period close. Approval executes and posts the reversal atomically; rejection resolves the request while leaving the original POSTED. The period-close service rechecks the pending count while holding the fiscal-period row lock, using the same period-first lock order as reversal requests and decisions.


## Persisted close runs and independent snapshot approval

The close-run API persists the checklist response as canonical JSON with a
SHA-256 digest and immutable creator provenance. A separate MANAGER can approve
or reject the captured snapshot. Approval re-evaluates the current checklist
under the fiscal-period row lock; a changed digest is recorded as STALE and
cannot be approved. REVIEW-only exceptions require explicit approver
acknowledgement and a reason.

An approved run is not a period closure. The existing close endpoint still
performs its own general-ledger revalidation. Some non-ledger AR/AP/Treasury
mutations do not yet share the fiscal-period lock, so freshness is verified at
the approval query boundary but cannot yet guarantee that no source changes
immediately afterward. See PERIOD_CLOSE_RUNS.md for the full contract and
remaining serialization work.


## AR source-mutation serialization

Application services acquire the configured fiscal-period lock before
customer-invoice create/update/issue, customer-receipt creation, receipt
allocation and allocation reversal. PostgreSQL BEFORE triggers enforce the
same OPEN-period requirement for customer-invoice INSERT/UPDATE/DELETE and
receipt/allocation/reversal INSERTs, including direct SQL writes that bypass
the services. Exact allocation retries remain read-only and can return the
already-persisted allocation without attempting a new mutation.

This is not yet a complete period-close write barrier: AP and Treasury source
mutations are the next domains to align. Source dates outside configured fiscal
periods remain outside the checklist and are not assigned to a period by this
guard.



## AP source-mutation serialization

Supplier invoice create/update/approve/cancel and supplier payment
record/allocation/reversal now acquire configured fiscal-period locks before
source-row locks. Supplier-invoice updates lock both the original and proposed
invoice dates; payment allocations lock the payment and invoice dates in
chronological order. PostgreSQL BEFORE triggers enforce the OPEN-period
requirement for supplier-invoice INSERT/UPDATE/DELETE and supplier-payment,
allocation and reversal INSERTs, including direct SQL writes. Exact
idempotent allocation and reversal retries remain read-only.

This does not yet close the Treasury mutation gap. Bank-statement imports,
AR/AP bank-reconciliation events and reconciliation ledger-link writes still
need the same period-lock protocol. Dates outside configured fiscal periods
remain outside the selected period's checklist.
