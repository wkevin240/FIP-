# FIP — Engineering Roadmap to Delivery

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
- [ ] Supplier invoice -> accounting entry boundary
- [ ] Supplier payment -> allocation -> general-ledger boundary
- [ ] Period-end control checklist
- [x] Role separation for implemented invoice, payment, receipt and reconciliation transitions

The AP and Treasury migration histories are joined by 20261130_0039. This is a schema-history convergence point; it does not itself create a supplier-payment bank match or a supplier-payment journal entry.

Each slice must reuse the existing ledger, tenant, audit and calculation boundaries rather than introduce parallel financial state.

### November 2026 — Financial operations and regulatory foundation

- [ ] Fixed-asset lifecycle and depreciation calculation boundary
- [ ] Inventory movement and valuation boundary
- [ ] Treasury cash position and cash forecasting primitives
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

The integration branch contains both the supplier invoice/payment lifecycle and the customer receipt/Treasury lifecycle. Revision 20261130_0039 joins the two Alembic heads so the combined schema has one upgrade path. CI must prove the full migration, AP and Treasury PostgreSQL contracts, and Alembic metadata parity before this integration is considered mergeable.

The integration exposes a read-only SupplierPayment-to-bank-debit candidate preview and an append-only supplier-payment reconciliation lifecycle. The preview searches tenant-scoped negative movements in matching account currency, reports exact amount/date or exact-reference candidates, conflicts and ambiguity, and includes the retained statement-file hash plus the exact imported source-line number/hash. Proposal requires exact amount/date/currency and complete, hash-verified source evidence. The event lifecycle supports proposal, maker-checker confirmation, rejection and reversal, with bank-transaction / supplier-payment row locks, idempotency, event sequencing, active-match uniqueness and transactional AuditLog entries. A payment cannot be reversed while a proposal or confirmation remains active. This workflow does not initiate a transfer, prove bank settlement or create a journal entry; linking to an existing verified POSTED journal entry remains a separate next step.

No OHADA or tax rule is inferred by this integration. Regulatory rules remain blocked until authoritative sources and effective dates are verified.


### Supplier payment to posted-ledger provenance — implementation slice

The supplier-payment reconciliation ledger-link slice is now implemented on a
stacked development branch pending CI and review. It adds an append-only link
from the latest confirmed supplier bank-debit reconciliation to an existing
POSTED journal entry. The link validates the retained statement file hash and
the exact imported source row, tenant, payment amount/date/currency, journal
maker-checker metadata, fiscal-period date and the full JournalEntryLine to
LedgerPosting correspondence. For an outgoing supplier payment, the mapped bank
ledger account must be credited exactly once and the journal must balance to
the bank-debit amount.

The link does not create or post a journal entry. It preserves a link chain when
a previously linked journal is reversed, and it blocks reconciliation reversal
until the latest linked journal entry is reversed. Customer-receipt and
supplier-payment reconciliation link tables also guard against using the same
journal entry in both domains. CI and review remain release gates; this work
must not be described as merged or production-deployed until those gates pass.
