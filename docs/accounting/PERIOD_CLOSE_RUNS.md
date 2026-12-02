# Persisted period-close runs and independent sign-off

## Scope

The close-run workflow captures the existing AR/AP/Treasury-aware fiscal-period
checklist as an immutable, tenant-scoped snapshot. It records the checklist
version, canonical JSON, SHA-256 digest, creator, creation event and subsequent
review decision.

The implementation is period-scoped. It does not reuse the older fiscal-year
sign-off prototype, which used a different control service and did not provide
the current period checklist or maker-checker event lifecycle.

## HTTP contract

- POST /api/v1/accounting/fiscal-periods/{period_id}/close-runs
  Permission: fiscal_period:create_close_run. Body contains a UUID request_id.
- GET /api/v1/accounting/fiscal-periods/{period_id}/close-runs/{run_id}
  Permission: fiscal_period:read_close_run.
- POST /api/v1/accounting/fiscal-periods/{period_id}/close-runs/{run_id}/decision
  Permission: fiscal_period:decide_close_run. Body contains a UUID request_id,
  approve, a mandatory reason and acknowledge_review_items.

ACCOUNTANT creates a snapshot. MANAGER independently approves or rejects it.
OWNER/ADMIN retain their existing administrative override, but the creator may
never decide their own run. AUDITOR may read only.

## Snapshot and freshness

The snapshot is built from the existing single-statement close checklist and
serialized as canonical JSON (sorted keys, compact separators, UTF-8). The
stored SHA-256 is calculated over those exact canonical bytes.

A create retry with the same organization, period and request UUID returns the
original run. It does not silently replace the captured snapshot.

Before approval, the service locks the fiscal-period row, re-evaluates the
checklist and compares its digest with the stored digest. A changed checklist
creates a durable STALE event and the approval is refused. A closed period
also makes an unapproved run stale. A read reports is_current and, while the
period is OPEN, the current checklist digest without mutating the event stream.

Approval is refused when the general-ledger hard gate is not passed. If
non-blocking REVIEW checks remain, the approver must explicitly acknowledge
them and provide a reason. Rejection is allowed with a mandatory reason.

## Persistence and database controls

- fiscal_period_close_runs stores the immutable snapshot and provenance.
- fiscal_period_close_run_events stores CREATED, APPROVED, REJECTED, STALE or CLOSED.
- PostgreSQL creates the initial CREATED event in the same transaction as the
  run row.
- The database enforces active tenant membership, creator/reviewer role
  boundaries, actor separation, event sequence, approval prerequisites and
  append-only UPDATE/DELETE/TRUNCATE protection.
- Run and event tables grant SELECT/INSERT to the API role and deny
  UPDATE, DELETE and TRUNCATE. This ACL is meaningful only when the API role
  is not the table owner and cannot assume the owner role.
- Production uses separate POSTGRES_USER (runtime) and
  POSTGRES_MIGRATION_USER (Alembic) credentials. Startup and readiness reject
  a runtime identity that owns the close-run tables, has mutation privileges
  on them, can create objects in public, or has superuser / role-management
  powers. See [PostgreSQL role separation](../security/POSTGRESQL_ROLE_SEPARATION.md).
- AuditLog events are appended in the same transaction as run creation and
  decisions.

## Mandatory final close

An APPROVED run is necessary but not sufficient to close the period. The
POST /api/v1/accounting/fiscal-periods/{period_id}/close operation now performs
the final transition under the fiscal-period row lock:

1. Select the latest close run by its database-assigned per-period
   sequence and require its latest event to be APPROVED. A newer PENDING,
   REJECTED or STALE run prevents use of an older approval.
2. Verify the stored canonical snapshot against its SHA-256 and require the
   current checklist version.
3. Re-capture the complete AR/AP/Treasury-aware checklist while holding the
   period lock and compare its digest with the approved digest.
4. Require the ledger hard gate and any REVIEW acknowledgement to remain valid.
5. Re-run the ledger close-readiness controls.
6. Append the immutable CLOSED close-run event, change the period status and
   append both audit records in the same transaction.


When no latest approved run exists, the close endpoint still evaluates the
current hard-readiness controls to return an actionable blocker (pending
reversal request, draft journal, unreconciled posting set or unbalanced ledger).
Passing those diagnostics never substitutes for independent approval: if the
period is otherwise ready, closure is still rejected until a current approved
run exists. When an approved run does exist, snapshot integrity and freshness
are checked first; a changed approved snapshot is terminally marked STALE
before any final readiness refusal, so the approval cannot be reused later.

Each close run receives a monotonic sequence while holding the
fiscal-period row lock. This avoids timestamp-tie ambiguity when a period is
reopened and closed again, and the same sequence determines which run is
eligible for final closure.

The database requires a CLOSED event for the latest close run before an
OPEN-to-CLOSED status transition. The event trigger requires the immediately
preceding event to be APPROVED, the same approval request identifier, an active
OWNER/ADMIN actor and the latest run for that period. The same event
sequence guard permits a terminal STALE event after APPROVED when the final
freshness check detects a changed checklist, and binds its review acknowledgement
to the approval event. Direct SQL status changes without a CLOSED event fail
with SQLSTATE 23514. Direct insertion of a period with status CLOSED is also
rejected; periods must be created OPEN. The application service is responsible
for canonical snapshot/hash and freshness revalidation; the database triggers
independently enforce the approved-event and transition sequence.

A snapshot changed after approval is refused at final close. The period remains
OPEN and a terminal STALE event is appended to the run; the operator must
capture and independently approve a new run, even if later mutations restore
the same checklist values. After successful closure, the run reports
status CLOSED and is_current=true. Reopening a period does not reactivate its
old close run; a new run and independent approval are required for the next
closure.

Only OWNER/ADMIN may execute the close operation under the existing
fiscal_period:close permission. ACCOUNTANT prepares the snapshot and MANAGER
performs the independent decision. The closer's CLOSED event is separate from
the approval event.


AR source writes now participate in the period-lock protocol. At the
application-service level, customer-invoice create/update/issue, customer-receipt
creation, receipt allocation and allocation reversal acquire the relevant
configured fiscal-period row lock before source-row locks. At the database
level, PostgreSQL BEFORE triggers guard customer-invoice INSERT/UPDATE/DELETE
and receipt/allocation/reversal INSERTs, including direct SQL writes that
bypass the application services. An AR mutation touching a configured CLOSED
period is rejected. The service locks periods in chronological order before
locking invoice or receipt rows.

Accounts Payable source writes now participate in the period-lock
protocol. Supplier-invoice create/update/approve/cancel and supplier-payment
record/allocation/reversal acquire the relevant configured period lock before
source-row locks. Invoice updates lock both the original and proposed invoice
dates; allocations lock both the payment date and invoice date in chronological
order. PostgreSQL BEFORE triggers guard supplier-invoice INSERT/UPDATE/DELETE
and supplier-payment, allocation and reversal INSERTs, including direct SQL
writes that bypass application services. Exact idempotent payment-allocation
and payment-reversal retries remain read-only and can return the persisted
result after period close.

Configured AR, AP and Treasury source writers now participate in the
period-first lock protocol, including invoices, receipts, payments, bank
imports, reconciliation events and reconciliation-to-ledger links. Dates
outside every configured fiscal period remain outside that period's checklist
and are not silently assigned to a neighbouring period. The final close
operation now requires the latest independently approved close run and
revalidates its snapshot under the period lock.

No OHADA/SYSCOHADA account mapping, tax treatment, cut-off rule, accrual or
provision is inferred. Synthetic fixtures prove persistence, authorization,
idempotency, freshness and database mechanics only; they do not prove
real-company accounting correctness or regulatory compliance.

## Controlled reopening

The CLOSED-to-OPEN transition is also guarded at PostgreSQL level. The
reopen service appends a `FISCAL_PERIOD_REOPENED` AuditLog record before
updating the period, in the same transaction. The period trigger requires a
fresh reopen record for that period whose audit sequence is later than the
latest `FISCAL_PERIOD_CLOSED` record and is the latest organization audit
record at the time of transition. It validates the recorded previous and
resulting statuses, a non-blank reason, and an active OWNER/ADMIN actor (or
the existing explicit superuser override). A reopen record from an earlier
close cycle cannot authorize a later reopening after the period has been
closed again.

A direct SQL CLOSED-to-OPEN update without this current-cycle evidence is
rejected with SQLSTATE 23514. The service and audit insertion remain atomic:
if the status transition fails, the audit record is rolled back with it.
Reopening remains an OWNER/ADMIN operation under `fiscal_period:reopen`;
this increment does not add a separate maker-checker reopen request/approval
workflow or encode a statutory reopening rule.

## Treasury bank-statement import locking

The Treasury import path now participates in the persisted period-close lock
protocol. After parsing a statement, `BankStatementImportService` locks every
distinct transaction date in chronological order before taking advisory import
resource locks or the bank-account row lock. This prevents a new import from
racing with close-run creation or approval.

Exact retries of an already persisted import remain read-only and are returned
before acquiring period locks. A new import is guarded even when all its rows
would otherwise be classified as duplicates, because it would still create new
import and source-line evidence for those dates.

Migration `20261201_0052` adds PostgreSQL BEFORE INSERT guards to
`bank_transactions` and `bank_statement_import_lines`. The shared
`fip_lock_open_periods_for_dates` function is called by both triggers, so
direct SQL inserts cannot bypass the configured OPEN-period check. A movement
date outside every configured fiscal period remains outside this protocol.

The following Treasury reconciliation section extends the same
period-first protocol to customer-receipt and supplier-payment event writers
and both reconciliation ledger-link writers. Together, the import and
reconciliation guards serialize the currently supported Treasury source
mutations with close-run capture, approval and final closure.


## Treasury reconciliation event and ledger-link locking

Migration `20261201_0053` extends the period-first protocol to both reconciliation
event streams and both reconciliation-to-ledger link registers:

- `bank_reconciliation_events` (customer receipts);
- `supplier_payment_bank_reconciliation_events` (supplier payments);
- `bank_reconciliation_ledger_links`;
- `supplier_payment_bank_reconciliation_ledger_links`.

Each new event or link resolves its immutable bank transaction date and calls
`fip_lock_open_periods_for_dates` in a PostgreSQL BEFORE INSERT trigger.
The `trg_00_` prefix makes the period row lock precede the existing
reconciliation triggers' bank-transaction and source-row locks. Direct SQL
inserts are subject to the same guard.

The application services follow the same order: unlocked reads resolve the
transaction date, exact idempotent retries return read-only, then new mutations
lock the configured fiscal period before the bank transaction and related
event/payment rows. Both ledger-link services re-check idempotency after
acquiring the serialization locks.

Exact retries of already persisted reconciliation events and ledger links
remain available after close. A new proposal, decision, reversal or ledger
link is refused for a configured CLOSED period. A transaction date outside
every configured fiscal period remains outside this protocol; FIP does not
silently assign it to a neighbouring period.

This closes the AR/AP reconciliation-writer gap for the current Treasury
source model. The mandatory final-close gate described above now requires a
current approved run under the period lock and records the CLOSED transition
in the append-only close-run event stream.

### Database-enforced close-run source revision fence

Migration `20261201_0056` adds a monotonic `fiscal_periods.source_revision`
counter. PostgreSQL source triggers advance it for date-scoped AR/AP/Treasury
mutations and for general-ledger journals, journal lines, ledger postings,
posted-journal reversal events, invoice-to-journal provenance links and period
boundary edits. The close-run insert trigger captures the current revision
while holding the period row lock.

APPROVED and CLOSED event inserts now require the captured revision to equal
the period's current revision. PostgreSQL also re-evaluates the hard general
ledger gate (draft journals, pending reversal requests, source-line/posting
reconciliation and trial-balance equality) before accepting either event and
again before the period status changes to CLOSED. A mutation after snapshot
capture therefore invalidates the run even when the checklist counts or
canonical JSON happen to remain unchanged. The service records a terminal
STALE event and returns HTTP 409 rather than using the old approval. A PostgreSQL
contract changes a supplier-invoice description without changing the canonical
checklist, proves the source revision alone invalidates the approval, and verifies
direct UPDATE/DELETE attempts are rejected after closure.

The application still verifies the canonical SHA-256 snapshot and the complete
AR/AP/Treasury checklist. The database revision fence is an additional
concurrency/integrity control, not an OHADA or tax rule. The database owner
and the trusted application database role remain privileged infrastructure
boundaries; this guard specifically prevents a stale approved run from being
closed through a direct event insert.



## Runtime preflight: immutable close-run evidence

The read-only PostgreSQL runtime preflight now verifies the four database
triggers that prevent historical close-run evidence from being rewritten or
removed:

- `trg_fiscal_period_close_runs_immutable` — BEFORE row UPDATE/DELETE;
- `trg_fiscal_period_close_runs_no_truncate` — BEFORE statement TRUNCATE;
- `trg_fiscal_period_close_run_events_immutable` — BEFORE row UPDATE/DELETE;
- `trg_fiscal_period_close_run_events_no_truncate` — BEFORE statement TRUNCATE.

For each required trigger, preflight checks that it exists, is enabled for
ordinary sessions or always enabled, has the exact timing/event/row-level
definition, and has no UPDATE-column restriction, WHEN predicate or trigger
arguments. It verifies that the trigger invokes the expected public
SECURITY INVOKER PL/pgSQL function with a zero-argument signature and the
reviewed function body. Missing or altered guards are reported as critical
findings. The check is read-only and does not repair catalog drift.

This is an additional deployment-time integrity check; it does not replace
the existing table ACL checks, the database event-sequencing constraints, or
the close service's snapshot freshness validation. It is point-in-time and
cannot prevent a database superuser from changing an object after preflight
has completed. No accounting or statutory rule is inferred by this check.
