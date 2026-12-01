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
- fiscal_period_close_run_events stores CREATED, APPROVED, REJECTED or STALE.
- PostgreSQL creates the initial CREATED event in the same transaction as the
  run row.
- The database enforces active tenant membership, creator/reviewer role
  boundaries, actor separation, event sequence, approval prerequisites and
  append-only UPDATE/DELETE/TRUNCATE protection.
- Run and event tables are granted SELECT/INSERT to fip_user and deny UPDATE,
  DELETE and TRUNCATE.
- AuditLog events are appended in the same transaction as run creation and
  decisions.

## Important boundary

An APPROVED close run is an approval of the captured checklist snapshot. It
does not close the fiscal period and does not replace close_period. The existing
close endpoint continues to re-evaluate its general-ledger hard gates.

This increment does not yet serialize every AR/AP/Treasury source mutation
against approval. The approval re-evaluates the single-statement checklist
while holding the fiscal-period lock, but some non-ledger source operations do
not currently acquire that lock. Therefore is_current is a point-in-time
freshness signal, not a guarantee that no source can change immediately after
the check. The next control increment must align source mutations with the
period lock before making this sign-off a mandatory close prerequisite.

No OHADA/SYSCOHADA account mapping, tax treatment, cut-off rule, accrual or
provision is inferred. Synthetic fixtures prove persistence, authorization,
idempotency, freshness and database mechanics only; they do not prove
real-company accounting correctness or regulatory compliance.
