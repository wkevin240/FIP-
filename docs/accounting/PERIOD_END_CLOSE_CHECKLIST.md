# Period-end close checklist — v1

## API

`GET /api/v1/accounting/fiscal-periods/{period_id}/close-checklist`

Permission: `fiscal_period:close`.

The endpoint is read-only. It does not create a close run, mutate invoices, post journals, append audit events, or change the fiscal-period status. It is available only while the selected period is OPEN, matching the existing close-readiness contract.

## Result semantics

The response separates two concepts:

- `ledger_gate_passed`: the existing technical conditions enforced by `close_period` are satisfied.
- `review_required`: at least one Accounts Payable review item needs human attention.

Each check reports its code, scope, severity, count, pass state, whether it blocks the existing close operation, and supporting details.

### Hard blockers

These are the controls already enforced by the period-close service:

1. No DRAFT journal entry remains in the selected period.
2. Posted journal lines reconcile one-to-one with immutable ledger postings.
3. The selected period trial balance is balanced.

The checklist exposes these controls; it does not replace them.

### Accounts Payable review items

The first operational extension reports supplier invoices whose invoice date falls inclusively within the selected period:

- `DRAFT_SUPPLIER_INVOICES`: invoices still awaiting approval.
- `APPROVED_SUPPLIER_INVOICES_WITHOUT_POSTED_JOURNAL`: approved invoices with no source-linked journal in POSTED status.
- `APPROVED_SUPPLIER_INVOICES_POSTED_OUTSIDE_PERIOD`: approved invoices with a source-linked POSTED journal, but no such journal whose fiscal period and entry date both fall inside the selected period.

The source-link check uses `supplier_invoice_journal_drafts` and the linked `JournalEntry` status. A DRAFT, REVERSED, missing, or voided source-linked journal does not count as a posted journal.

## Important operating boundary

AP checks have severity `REVIEW` and `blocks_close=false` in v1. They set `review_required=true`, but do not change `ledger_gate_passed` and do not prevent the existing close endpoint from closing a period whose ledger hard gates pass.

This is deliberate. The repository does not yet define a formally approved accounting policy that makes every invoice-date exception a legal close blocker. In particular, the endpoint does not infer an accrual, a cut-off adjustment, an accounting date, or a tax treatment. A finance reviewer must investigate the reported exceptions.

The checklist is calculated on demand and is not a persisted sign-off. Its AP counts are calculated in separate tenant-scoped SQL statements; v1 does not promise a single repeatable-read snapshot across every check. Concurrent invoice or journal changes can therefore be reflected at different points in the response. Re-run the checklist before acting on review items. The close endpoint re-evaluates its existing hard ledger controls at the time of closing; it does not require a review acknowledgement in this version.

## Not covered yet

This is an AP-aware first increment, not a complete period-end close process. It does not yet assess:

- customer invoices, receipt allocations, or AR subledger completeness;
- supplier-payment reconciliation and bank-statement exceptions;
- unmatched bank movements not classified as supplier payments;
- payroll, fixed assets, inventory, tax declarations, accruals, provisions, or FX revaluation;
- independent review approval or a durable close-run snapshot.

These controls must be added only when their source records and decision semantics are sufficiently defined. No OHADA/SYSCOHADA or Cameroon tax rule is inferred by this checklist.

## Evidence boundary

Automated fixtures can prove query scoping and status mechanics only. They do not establish that an organization's invoices are complete, that a selected account is correct, or that the financial statements comply with OHADA or national tax law.
