# Accounting controls

FIP treats the posted ledger as the authoritative financial movement layer.

## Journal entry lifecycle

`DRAFT -> POSTED`

A draft is mutable through the application layer. Posting requires:

- an organisation-scoped fiscal period;
- an open period;
- an entry date inside the period;
- active organisation-scoped accounts;
- at least two lines;
- exactly one side per line;
- non-negative monetary amounts;
- equal total debit and credit;
- no existing ledger posting for the entry.

Posting creates one immutable `LedgerPosting` per journal line and changes the journal status in the same database transaction.

## Idempotency

Financial commands carry an idempotency key scoped to the organisation. Reusing a key with a different canonical request payload is rejected with a conflict. This prevents retrying an API request from silently creating a second financial event.

For journal reversals, the key is also bound to the target original journal through the persisted `reversal_of_id`. A retry against the same original returns the existing reversal only when the request hash matches, the reversal is `POSTED`, and the original is `REVERSED`. Reusing the key against another original journal, an ordinary journal, or a changed reversal payload returns HTTP 409. This makes a retry after the successful status transition deterministic without allowing an unrelated reversal to be returned.

## Reversal

A posted entry is never edited to undo its financial effect. The reversal command creates a new journal entry with the debit and credit sides swapped, posts that entry, and links it to the original through `reversal_of_id`.

Reversal creation, reversal ledger posting and marking the original entry `REVERSED` are committed as one database transaction. If a database integrity error occurs, the transaction is rolled back rather than leaving a posted reversal without the corresponding lifecycle update on the original entry.

Only one reversal is allowed for an original entry. A reversal requires an open fiscal period and a date inside that same period. The original entry is then marked `REVERSED` for lifecycle visibility; its original ledger postings remain intact. The reversal actor must differ from the original journal creator, and the operation writes a durable `JOURNAL_ENTRY_REVERSED` AuditLog event in the same transaction.

The current command posts the reversal immediately; it does not yet provide a separate maker-checker approval step for posted-journal reversals. Cross-period reversal and correction policy also remain unsupported and require a separately approved accounting policy before implementation.

## Period closing

A fiscal period can be closed only when:

- it is organisation-scoped and currently `OPEN`;
- no draft journal entries remain in the period;
- posted journal entries reconcile to immutable ledger postings;
- the period trial balance is balanced.

The existing close operation enforces these technical ledger gates and records the close in AuditLog.

## AR/AP/Treasury-aware close checklist (v3)

`GET /api/v1/accounting/fiscal-periods/{period_id}/close-checklist` exposes the existing ledger blockers plus two read-only Accounts Receivable, three Accounts Payable and two Treasury review counts:

- customer invoices dated in the period that remain DRAFT;
- customer receipts dated in the period whose amount exceeds active allocations after excluding reversed allocations;
- supplier invoices dated in the period that remain DRAFT;
- approved supplier invoices with no source-linked POSTED journal;
- approved supplier invoices whose source-linked POSTED journal is outside the selected period;
- imported bank movements without a latest confirmed customer-receipt or supplier-payment match;
- confirmed bank matches without a linked journal currently in POSTED status.

The response distinguishes `BLOCKER` checks from `REVIEW` checks. AR, AP and Treasury review items set `review_required`, but do not currently block `close_period`. This is an explicit policy boundary, not an implicit approval: FIP has not yet defined a formally approved cut-off/accrual policy that would make every invoice or bank-reconciliation exception a hard close blocker.

Treasury review checks count imported bank movements in the period that lack a latest confirmed customer-receipt or supplier-payment match, plus confirmed matches without a link to a journal currently in `POSTED` status. They use append-only event histories and ledger-link provenance; they count movements rather than aggregating amounts across currencies. A link to a DRAFT or REVERSED journal does not satisfy the posted-link check.

The checklist is calculated on demand, is not a persisted sign-off, and does not mutate financial state. Customer invoice-to-ledger provenance and full AR subledger-to-ledger completeness, bank-match posting-period cut-off, payroll, tax, fixed assets, inventory, FX revaluation, and independent close approval are not yet included. See `docs/accounting/PERIOD_END_CLOSE_CHECKLIST.md` for the response contract and limitations.

No OHADA/SYSCOHADA or tax treatment is inferred by the checklist.

AR review counts are derived from the existing customer-invoice, customer-receipt, allocation and allocation-reversal records. A reversed allocation is excluded from the active allocated amount, matching `CustomerReceiptRepository.sum_allocated_for_receipt`. Unapplied receipt counts are review signals only; customer advances and partial allocations may be legitimate. FIP does not currently persist a dedicated customer-invoice-to-journal source link, so the checklist deliberately does not infer ledger recognition from references or idempotency keys.


## Posted journal reversal approval

Posted journal reversals now use an append-only maker-checker event stream. An active ACCOUNTANT/OWNER/ADMIN requests reversal with a mandatory reason; an independent MANAGER/OWNER/ADMIN approves or rejects it. The original journal creator cannot request or decide, and the requester cannot decide their own request. Approval and reversal posting are one transaction: the approval event, opposite-line reversal journal, LedgerPosting rows, original REVERSED status and audit events either all commit or all roll back. Exact retries return the same reversal; changed payloads and cross-source idempotency-key reuse are rejected.

PostgreSQL guards enforce event append-only behavior (including rejection of TRUNCATE), contiguous event sequencing, role and actor separation, approved-request linkage for reversal-journal creation/posting, and the requirement that an original journal can become REVERSED only after its approved reversal is POSTED. A pending request blocks period close. The close checklist reports it as a GENERAL_LEDGER blocker. A deferred PostgreSQL pair check also requires the reversal journal's line set to be the exact inverse of the source (same line numbers and accounts, swapped debit/credit), and prevents an approval event from committing without the matching POSTED reversal, REVERSED source transition and complete one-to-one LedgerPosting projections for both journals.

A REVERSED source journal remains part of ledger reconciliation because its original LedgerPosting rows are retained and offset by a separate reversal journal. Expected journal lines therefore include both POSTED and REVERSED journals. This is a ledger-history rule, not a regulatory account classification.

The current workflow keeps the reversal in the original fiscal period. Cross-period corrections and their date policy remain unsupported pending a separately approved accounting policy. No OHADA/SYSCOHADA or tax rule is inferred.
