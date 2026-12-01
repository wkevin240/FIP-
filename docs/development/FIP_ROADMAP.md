# FIP — Engineering Roadmap to Delivery

**Status convention:** `[x]` means implementation and automated tests exist on the active development/integration branch. It does not mean the work is merged into `main`, deployed, or independently validated against real accounting records.

FIP is being developed as a Financial Operating System, not as a collection of CRUD screens. The delivery target is **31 December 2026**. The roadmap therefore prioritizes complete, verifiable vertical slices over breadth without executable business logic.

## Delivery principles

1. **Evolve continuously, but do not outrun the financial core.** Each new module must connect to the same tenant, accounting, control, audit and calculation foundations.
2. **Ship vertical slices.** A capability is valuable only when its domain rules, persistence, API, controls, tests and failure semantics work together.
3. **No fabricated proof.** Missing authoritative business data remains an explicit verification blocker; synthetic fixtures may test mechanics but never prove real-world accounting correctness.
4. **Regulatory provenance is mandatory.** OHADA accounting rules and national tax rules are versioned separately and are encoded only after verification against authoritative sources.
5. **December is a delivery date, not a reason to weaken invariants.** Scope is reduced before correctness is reduced.

## Target architecture

```text
Experience / API
       |
Application workflows
       |
Financial domains
  Accounting | AR/AP | Inventory | Assets | Treasury | Banking | Tax | Finance
       |
Controls + Audit + Workflow
       |
Shared deterministic Calculation Kernel
       |
Financial source of truth
  Journal -> POSTED Ledger -> verified facts
       |
PostgreSQL / integrations / documents
```

The kernel is shared infrastructure for deterministic financial calculations. Domain engines own their business semantics. AI remains above verified financial facts and cannot bypass authorization or accounting controls.

## Delivery sequence

### September 2026 — Accounting core and architecture stabilization

- [x] Tenant-aware accounting reads
- [x] Journal-entry invariants and posting model
- [x] Immutable ledger postings
- [x] Trial balance and general ledger
- [x] Journal-to-ledger reconciliation
- [x] Period/date validation
- [x] Deterministic Calculation Kernel with Decimal arithmetic
- [x] Explicit profitability mappings with rule version and effective dates
- [x] Ledger -> profitability facts -> P&L orchestration
- [x] Read-only profitability API
- [x] Period close gated by ledger integrity
- [ ] Resolve and merge the calculation-kernel branch cleanly into the accounting hardening line
- [x] Controlled period reopening with mandatory reason and audit trail
- [x] Durable audit-event persistence
- [x] Accounting API integration verification against PostgreSQL migrations

### October 2026 — First operational financial slices

Priority is executable business capability, not empty module scaffolding.

- [x] Customer master data foundation
- [x] Customer invoice draft / issue boundary
- [x] Customer invoice -> immutable, versioned source-linked journal drafts with maker-checker void/replacement and POSTED-ledger provenance (branch-level; disposable PostgreSQL API fixtures only; no real-company accounting verification)
- [x] Customer receipt capture, allocation and append-only allocation reversal
- [x] Supplier master data foundation
- [x] Supplier invoice intake, approval segregation and UTC approval provenance
- [x] Approved supplier invoice exposure aging (not a settled balance)
- [x] Supplier payment capture, invoice allocation, idempotent reversal and supplier-identity snapshot
- [x] Read-only supplier payment -> bank-debit candidate preview (not a confirmed reconciliation)
- [x] Bank statement import with retained source evidence and balance-continuity validation
- [x] Customer receipt matching with maker-checker reconciliation events
- [x] Confirmed customer receipt reconciliation linked to an existing POSTED journal entry
- [x] Supplier payment -> Treasury bank-debit reconciliation (append-only proposal / confirm / reject / reverse with exact source evidence and maker-checker; general-ledger linking remains separate)
- [x] Organization functional-currency configuration foundation (one-time, pre-first-journal; existing history is not backfilled; implemented and tested on the integration feature branch)
- [x] Supplier invoice manual accounting-coding proposal with explicit tenant accounts and maker-checker (branch-only; no journal is created or posted)
- [x] Supplier invoice -> balanced DRAFT journal -> POSTED ledger path through the shared posting service, with append-only maker-checker void and controlled replacement; PostgreSQL tests cover posting after rejection and blocking pending/approved voids (branch-level; no real-record validation)
- [x] Supplier payment -> allocation -> bank-debit reconciliation -> provenance link to an existing POSTED ledger entry (implemented on the stacked integration branch; not yet merged/deployed)
- [ ] Period-end control checklist (AR/AP/Treasury read-only v4 implemented on the stacked branch; customer-invoice provenance is now source-linked; AR draft void/replacement, bank-link cut-off, tax and independent sign-off remain open)
- [x] Role separation for implemented invoice, payment, receipt and reconciliation transitions

The AP and Treasury migration histories are joined by 20261130_0039. This is a schema-history convergence point; it does not itself create a supplier-payment bank match or a supplier-payment journal entry.

Each slice must reuse the existing ledger, tenant, audit and calculation boundaries rather than introduce parallel financial state.

### November 2026 — Financial operations and regulatory foundation

- [ ] Fixed-asset lifecycle and depreciation calculation boundary
- [ ] Inventory movement and valuation boundary
- [x] Read-only latest imported statement-balance position per active bank account and currency, with explicit missing/ambiguous coverage (branch-level; not bank-confirmed or forecast)
- [ ] Cash forecasting primitives
- [ ] Financial statement foundation: P&L, balance sheet and cash-flow projections where source coverage is sufficient
- [ ] Tax-rule model: jurisdiction, authority, tax type, legal reference, effective dates, version and provenance
- [ ] First verified Cameroon tax rules only after official-source review
- [ ] Regulatory/audit evidence model
- [ ] Reporting exports with traceable source references

### December 2026 — Integration, proof and release hardening

- [ ] End-to-end authentication and tenant-isolation verification
- [ ] PostgreSQL migration upgrade/downgrade verification
- [ ] Financial-control regression suite
- [ ] Reconciliation regression suite
- [ ] API contract and authorization regression suite
- [ ] Production deployment and recovery checks
- [ ] Performance checks on representative data volumes
- [ ] Independent accounting verification of supported financial statements
- [ ] Authoritative grand-ledger/Sage comparison when an authorized real ledger is available
- [ ] Release documentation and operational runbook
- [ ] Final scope review: unsupported capabilities remain explicitly marked NOT_READY rather than presented as complete

## Definition of done for a financial capability

A financial feature is not complete merely because an endpoint returns HTTP 200. It must have:

- Domain invariants expressed in code
- Tenant and authorization boundaries
- Deterministic monetary arithmetic
- Transactional persistence where multiple records must change together
- Negative-path and authorization tests
- Auditability for material mutations
- Explicit status and failure semantics
- Migration coverage where persistence changes
- Documentation of assumptions and regulatory sources
- CI verification before merge
- An explicit proof status distinguishing tested mechanics from verified accounting outcomes

## Release gates

### Gate A — Financial correctness

No known violation of double-entry, ledger immutability, period boundaries, tenant isolation or deterministic calculation contracts.

### Gate B — Operational completeness

The supported December scope must execute real workflows from business transaction to accounting state and reporting result, rather than exposing disconnected CRUD endpoints.

### Gate C — Evidence

Every material financial result must be traceable to its source transactions, rules and calculation version. Where external authoritative evidence is required but unavailable, FIP must say so explicitly.

### Gate D — Production readiness

CI, migrations, authorization, audit, recovery and deployment checks must be verifiable before release.

## Current focus

The AP/Treasury integration line is represented by PR #155, with supplier-invoice accounting work stacked through PR #163. PR #163 adds authenticated HTTP coverage for the full invoice-to-ledger lifecycle; its master data and open period remain synthetic, rollback-scoped PostgreSQL fixtures. PRs #147–#154 supply the AP/Treasury convergence, supplier-payment reconciliation and ledger-provenance controls; #156 adds immutable functional-currency configuration; #157–#158 add approved manual invoice coding and serialize its decisions against account/supplier deactivation; #159 creates a source-locked DRAFT journal; #160 adds append-only maker-checker void and replacement; and #161 exercises the real JournalEntryService posting path, including LedgerPosting persistence, void-state blocking and posting-audit idempotency. These are branch-level contracts until the dependency chain is reviewed and merged.

Current head-associated FIP CI results for the supplier-invoice stack are: PR #156 run #1444 SUCCESS, #157 run #1498 SUCCESS, #158 run #1501 SUCCESS, #159 run #1518 SUCCESS, #160 run #1541 SUCCESS and PR #161 run #1557 SUCCESS on head c0d3c81eda6209c9b63bd4ecc349783cf2a7ac23. PR #161's first run #1549 exposed a test-only MissingGreenlet after a savepoint rollback; the test now captures scalar identifiers before that negative path, and corrected runs #1553 and #1555 passed. PR #155 integration FIP CI run #1418 is SUCCESS, but its separate Claude Code Review run #24 failed without producing a review; independent review is therefore still outstanding. These PRs remain open and in Draft; no result means merged, deployed or reconciled against real business records. The full stack must be reviewed and integrated against the current main before release.

The supplier-payment preview searches tenant-scoped negative movements in matching account currency, reports exact amount/date or exact-reference candidates, conflicts and ambiguity, and carries file- and row-level source provenance. Proposal requires exact amount/date/currency and complete source evidence. The append-only event lifecycle supports proposal, maker-checker confirmation, rejection and reversal, with bank-transaction / supplier-payment row locks, idempotency, event sequencing, active-match uniqueness and transactional AuditLog entries. A payment cannot be reversed while a proposal or confirmation remains active. The ledger-link step validates the retained statement evidence, source row, journal maker-checker metadata, fiscal period and complete JournalEntryLine-to-LedgerPosting correspondence. It only links to an existing POSTED entry; it does not initiate a transfer, prove bank settlement, create or post a journal, infer counterpart accounts, or apply tax/OHADA mappings.

No OHADA or tax rule is inferred by this integration. Regulatory rules remain blocked until authoritative sources and effective dates are verified.


### Supplier payment to posted-ledger provenance — implementation slice

The supplier-payment reconciliation ledger-link slice is implemented on the
stacked integration branch and its PR-head CI run passed. It adds an append-only
link from the latest confirmed supplier bank-debit reconciliation to an
existing POSTED journal entry. The link validates the retained statement file
hash and exact imported source row, tenant, payment amount/date/currency,
journal maker-checker metadata, fiscal-period date and complete
JournalEntryLine-to-LedgerPosting correspondence. For an outgoing supplier
payment, the mapped bank ledger account must be credited exactly once and the
journal must balance to the bank-debit amount.

The link does not create or post a journal entry. It preserves a link chain when
a previously linked journal is reversed, and blocks reconciliation reversal
until the latest linked journal entry is reversed. Database guards serialize
AR and AP claims on the shared journal-entry row and reject a cross-domain
reuse. PR #154 adds a PostgreSQL concurrency test for that boundary. This is
still branch-level implementation: it is not merged or production-deployed,
and no real supplier payment has been reconciled by these tests.


### Functional-currency prerequisite — implemented on the integration feature branch

The accounting integration branch now contains a tested organization-level functional-currency setting (FIP CI run #1440). It is nullable for all existing organizations and is never backfilled from bank accounts, supplier invoices, or payment currencies. First-time configuration is allowed only before the organization's first journal entry; after configuration it is immutable. The PostgreSQL organization-row lock shared with journal-entry inserts serializes configuration against concurrent journal creation.

This is a prerequisite for a future supplier-invoice-to-journal workflow, not that workflow itself. It is not yet merged into main or deployed. It does not define account mappings, tax treatment, exchange rates, or OHADA classifications. Foreign-currency invoice posting remains unsupported until a separately reviewed exchange-rate and accounting policy exists.


### Supplier invoice accounting coding — implementation slice

A tenant-scoped, versioned coding proposal now records the accountant's
explicit debit allocations for the invoice subtotal, a manually selected
tax-component account when a tax amount exists, and the supplier-payable
liability account. It requires an approved invoice and an exact match between
invoice currency and the configured functional currency. Account selections
must be active and belong to the same organization; subtotal allocations must
sum exactly to the stored subtotal.

A separate manager/administrator decision approves or rejects the proposal.
The invoice creator, invoice approver, coding creator and coding reviewer are
kept separate. PostgreSQL guards tenant references, account types, deferred
subtotal equality, active-proposal uniqueness, immutable decisions and
post-decision line immutability. Creation and decision append AuditLog events
transactionally.

The approved coding now feeds a source-locked JournalEntry in DRAFT status.
The shared JournalEntryService can post that journal to one LedgerPosting per
source line. PostgreSQL integration tests cover the actual service path after a
rejected void, verify exact debit/credit totals and the AuditLog hash chain, and
prove that pending or approved void states leave the journal in DRAFT with no
ledger rows. Repeated posting is idempotent and does not append a duplicate
posting audit event. This remains branch-level implementation: it is not
merged, deployed or verified against real supplier invoices. It does not
calculate VAT, determine deductibility, infer OHADA account mappings or perform
FX conversion.


PR #163 now provides the full invoice-to-ledger HTTP proof: invoice creation and approval, manual coding and independent approval, source-linked journal draft creation and shared ledger posting. Its master data and open period remain rollback-scoped PostgreSQL fixtures. This proves workflow mechanics, not real-company account classification, tax treatment, bank settlement or production deployment.

### Period-end close checklist — AR/AP/Treasury review extension

PR #164 adds the read-only `GET /api/v1/accounting/fiscal-periods/{period_id}/close-checklist` endpoint and its first AP review controls. PR #165 extends it with Treasury review counts for imported bank movements without a latest confirmed customer-receipt or supplier-payment reconciliation and confirmed matches without a linked journal currently in POSTED status. PR #166 consolidates the period, general-ledger, AP and Treasury reads into one SQL statement snapshot. The current AR increment adds review counts for customer invoices still in DRAFT and customer receipts with an unapplied balance after excluding reversed allocations.

The existing close gate is intentionally unchanged. AR, AP and Treasury exceptions set `review_required` but are not hard blockers. The checklist remains on-demand, not a persisted sign-off; its period, GL and subledger controls are read by one SQL statement and share one PostgreSQL statement snapshot. This does not lock the period or prevent later activity. The customer-invoice accounting-entry path does not yet persist a dedicated source-to-journal link, so no AR invoice-to-ledger completeness claim is made and no reference/idempotency-string inference is used. Bank-link posting-period cut-off, payroll, tax, fixed assets, inventory, FX revaluation and independent close approval remain open. No OHADA/SYSCOHADA or tax rule is inferred.


### Period-close checklist snapshot consistency

The AP/Treasury close checklist has been refactored to return the selected period, GL reconciliation, trial-balance totals and subledger review counts from one SQL statement. A PostgreSQL integration test asserts the one-SELECT contract. This removes the prior mixed-statement snapshot limitation but is not a durable close run, a period lock, or an independent sign-off.

### AR close-review evidence — current increment

The checklist adds `DRAFT_CUSTOMER_INVOICES` and `CUSTOMER_RECEIPTS_WITH_UNAPPLIED_BALANCE` as REVIEW-only checks. The receipt count uses the same active-allocation semantics as the customer receipt repository: a full allocation reversal removes that allocation from the active sum. Counts are per receipt and do not aggregate different currencies. These signals do not classify customer advances as errors and do not block period closure.

The current customer invoice accounting-entry service creates a journal entry but does not persist a dedicated invoice-to-journal provenance record. Until that relationship is implemented with tenant-scoped database integrity and tests, the close checklist must not infer AR recognition from invoice number, journal description, or an idempotency-key convention.


### Posted journal reversal approval — implementation increment

The active accounting hardening branch adds an append-only request/decision lifecycle for posted journals. The requester and approver are separated by role and actor identity; approval creates and posts the opposite-line reversal journal in the same transaction as the approval event. A pending request blocks period close. Ledger reconciliation now includes both POSTED and REVERSED source journals because reversal does not delete original postings. PostgreSQL integration tests are required before this increment is considered validated. It remains branch-level until review and merge; no real-company correction has been tested.


### Period-close source locking — AR increment

PR #174 adds a shared date-to-period lock helper and PostgreSQL guards for
customer invoices, customer receipts, receipt allocations and allocation
reversals. The AR service paths acquire the period lock before their source-row
locks; database triggers repeat the OPEN-period guard for direct SQL writes.
A PostgreSQL contract proves that an AR receipt created after a persisted
close-run snapshot changes its digest and makes approval stale, and that
mutations against a CLOSED period are rejected at both service and database
layers.

This is deliberately partial: AP invoice/payment mutations, bank-statement
imports and AR/AP bank-reconciliation event writers still need period-lock
coverage. A date not covered by a configured fiscal period remains outside
that period's close checklist. The close-run approval is still not a mandatory
period-close gate.



### Period-close source locking — Accounts Payable increment

PR #175 extends the period-first mutation protocol from AR to AP. Supplier
invoice create/update/approve/cancel and supplier payment record/allocation/
reversal acquire the configured fiscal-period lock before source-row locks.
The invoice update path locks both old and proposed invoice dates; payment
allocation locks both payment and invoice dates in chronological order.
Migration 20261201_0051 adds PostgreSQL BEFORE triggers for supplier-invoice
INSERT/UPDATE/DELETE and supplier-payment, allocation and reversal INSERTs,
so direct SQL writes are guarded as well.

The PostgreSQL close-run contract proves that an AP invoice created after a
snapshot makes that snapshot stale, that service mutations are rejected for a
CLOSED period, that direct SQL mutations fail with SQLSTATE 23514, and that
exact payment-reversal retries remain read-only after close. This does not yet
cover Treasury bank-statement imports, AR/AP bank-reconciliation event writers
or reconciliation ledger-link writers; those remain prerequisites before an
approved close run can become a mandatory close gate.

### Period-close source locking — Treasury bank-import increment

PR #176 adds period-first locking to bank-statement imports. The import service
locks every parsed transaction date before advisory resource and bank-account
locks; exact retries of an existing import remain read-only after close.
Migration 20261201_0052 adds PostgreSQL guards to bank-transaction and
bank-statement-import-line inserts, including direct SQL writes. The close-run
PostgreSQL contract proves that a new import makes a captured snapshot stale,
that service imports are rejected for CLOSED periods (including duplicate-only
imports), and that direct SQL inserts fail with SQLSTATE 23514.

Customer-receipt and supplier-payment reconciliation events and both
reconciliation-to-ledger link writers remain outside this increment. They must
also acquire period locks before their bank/source row locks before sign-off
can become a mandatory close prerequisite.


### Period-close source locking — AR/AP reconciliation increment

PR #177 extends the period-first protocol from bank-statement imports to both
AR/AP reconciliation event streams and both reconciliation-to-ledger link
registers. Migration `20261201_0053` adds four PostgreSQL BEFORE INSERT
triggers that resolve the immutable bank transaction date and call the shared
`fip_lock_open_periods_for_dates` guard before the existing reconciliation
triggers acquire bank/source row locks.

The four application services resolve exact idempotent retries before
locking, then acquire the period lock before the bank transaction and related
source rows for new mutations. Ledger-link services repeat the idempotency
lookup after the serialization locks. PostgreSQL contracts cover exact
retries after close, new service mutations refused with HTTP 409, and direct
SQL event/link inserts rejected with SQLSTATE 23514.

This closes the AR/AP reconciliation-event and ledger-link source-mutation
gap for configured periods. Dates outside configured periods remain outside
the protocol. The subsequent mandatory-close increment below now requires a
current approved run under the period lock. No OHADA/SYSCOHADA or tax treatment
is introduced.


### Mandatory approved period close — PR increment

The final close command now requires the latest close run to have an
independent APPROVED event. Under the fiscal-period row lock it verifies the
stored canonical snapshot/hash and checklist version, re-captures the complete
AR/AP/Treasury checklist, checks freshness and review acknowledgement, and
re-runs the ledger hard gates before changing the period status.

A CLOSED event is appended to the close-run event stream in the same
transaction as the OPEN-to-CLOSED status transition and both audit records.
PostgreSQL rejects a direct status transition unless the latest close run has
a CLOSED event; the event guard requires the immediately preceding APPROVED
event, the same approval request ID, the latest run and an active OWNER/ADMIN
closer. A snapshot that changes after approval is refused, records a terminal
STALE event and remains is_current=false; a new run and independent approval
are required. Direct insertion of a CLOSED period is rejected.
Reopening does not reactivate the previous close run.
Historical CLOSED runs remain readable but are not reported current after a later reopen/re-close cycle.
Close runs receive a database-assigned per-period sequence under the period lock; the latest sequence, not timestamp tie-breaking, determines which run can close the period.
This mandatory-close increment supersedes the earlier roadmap notes above that described the approved run as non-mandatory while AR/AP/Treasury source locks were incomplete.

This increment does not introduce accounting cut-off rules, OHADA/SYSCOHADA
mappings, accruals, provisions or tax treatment. Dates outside configured
fiscal periods remain outside the period-lock protocol and need a separately
approved policy before they can be included in a close boundary.

### Database freshness fence for mandatory period close — current increment

Migration `20261201_0056` adds a monotonic source revision to each fiscal
period and captures it on every newly created close run under the period row
lock. Existing date-based AR/AP/Treasury guards advance the revision, and new
PostgreSQL triggers cover journal entries, journal lines, ledger postings,
posted-journal reversal events and invoice-to-journal provenance links. Period
boundary edits also advance the revision.

The database rejects APPROVED/CLOSED close-run events when the captured
revision is no longer current and independently re-evaluates the hard GL gate.
The period status trigger repeats these checks at the OPEN-to-CLOSED
transition. The close service marks a changed run STALE and requires a new
snapshot and independent approval. A PostgreSQL integration contract mutates
the GL after approval, proves the direct SQL CLOSED-event insert is rejected,
and verifies that the service leaves the period OPEN.

This is a database concurrency and integrity guarantee, not an accounting
classification or regulatory interpretation. The canonical application
snapshot remains separately SHA-256 verified; the trusted database owner and
application role remain privileged infrastructure boundaries.
