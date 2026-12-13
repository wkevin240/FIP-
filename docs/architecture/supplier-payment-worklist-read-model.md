# Supplier payment worklist read model

## Purpose

The supplier-payment worklist is a tenant-scoped, read-only projection. It does not create, reverse, allocate, reconcile, or post financial records.

## Allocation fields

The response exposes two different views of retained allocation rows:

- `historical_allocated_amount` and `historical_allocation_count` describe all persisted allocation rows for the payment. Reversal does not delete this history.
- `active_allocated_amount` and `active_allocation_count` describe allocations currently effective for the payment. A reversed payment reports zero for both.
- The legacy `allocated_amount` and `allocation_count` fields retain their active-value semantics for compatibility.
- `unapplied_amount` is the remaining amount available for allocation only while the payment is not reversed. A reversed payment reports zero.

All amount fields are represented at the application's currency precision. Historical allocation totals are evidence of retained allocation records; they are not a claim that the payment remains settled or that a bank debit occurred.

## Query and tenant boundary

The worklist scopes the payment query and its allocation aggregate to the requested organization. The allocation aggregate is grouped by organization and payment before it is joined to the payment rows. This prevents invoice-level joins or unrelated tenants from multiplying or leaking allocation totals.

Reversal is joined by both organization and payment. The database constraints and transactional service operations remain authoritative for persistence and lifecycle transitions; this read model only projects their persisted state. When reversal checks the latest bank-reconciliation event, the event sequence is reduced per `(organization_id, bank_transaction_id)` and the latest-event join includes the organization key. The organization predicate already scopes the aggregate; carrying the key through grouping and joining makes that tenant boundary explicit at both query stages and safer to preserve during future refactors.

## Pagination

The worklist uses descending keyset order on `(payment_date, id)`. Its signed cursor is bound to the organization and normalized filter set. Clients must treat the cursor as opaque and pass it unchanged to retrieve the next page. A row inserted ahead of an already-issued cursor remains before that cursor and is not repeated on subsequent pages; this is keyset traversal, not a point-in-time snapshot. Rows inserted behind the cursor may be observed by later pages. The service boundary rejects cursors that are not strings, are empty, or exceed 1,024 characters before decoding; invalid cursors are rejected before database access.

## Validation boundary

PostgreSQL integration tests exercise disposable fixtures and database constraints. A passing CI run validates the configured test environment at the exact commit only; it does not verify production records, bank settlement, or accounting treatment. No accounting entry is created or changed by this read model.

## Verified CI evidence

- GitHub Actions FIP CI run #2562 (run ID `49062840358`) completed successfully for exact commit `6a7412cfff9fdb08f5267d12a27caf1d3990f268`.
- Run #2562 was triggered by a push. Its single `test` job completed all 55 substantive validation steps, including unit tests, PostgreSQL migrations and invariants, supplier invoice/payment contracts, migration downgrade/re-upgrade, migration drift, runtime-role separation, strict preflight, and inherited TRUNCATE-grant checks.
- The exact-head lookup for the `pull_request` event returned no workflow run for this SHA; the successful push run is not represented as a PR-event run.
- Earlier implementation commits `47468722f6f941d869effbd510f36dd487637ce6` and `b2de52fc3b5bd7cb289984862de8b3f4bee010d4` were independently validated by runs #2555 and #2556.
- Workflow links: https://github.com/wkevin240/FIP-/actions/runs/49062840358, https://github.com/wkevin240/FIP-/actions/runs/49041498813, and https://github.com/wkevin240/FIP-/actions/runs/49036257735.
- Each result applies only to its exact commit and configured CI environment. It is not a production-database, production-load, or production-concurrency certification. Any later commit requires its own validation.


## Exact-head validation — cursor hardening

- GitHub Actions FIP CI run #2563 (run ID `49067989180`) completed with **SUCCESS** for exact branch head `55fc41053d37b1b9d391a4e54804137d4c76171a`.
- The single `test` job completed all 55 configured validation steps. In particular, step 42 (`Verify supplier invoice and payment PostgreSQL contracts`) succeeded, as did unit tests, migration apply/downgrade/re-upgrade, migration drift, PostgreSQL runtime-role separation, strict preflight, and inherited TRUNCATE-grant checks.
- The exact-head lookup for the `pull_request` event returned no workflow run; the successful run was triggered by `push`.
- This validates the configured CI environment at this exact SHA only. It is not a production database, production-load, or independent production-concurrency certification. No local pytest run is claimed.

## Payment reversal and reconciliation concurrency boundary

The payment reversal service acquires a row-level `FOR UPDATE` lock on the tenant-scoped supplier payment before it reads the latest reconciliation event and decides whether reversal is allowed. The latest-event lookup is scoped and grouped by `(organization_id, bank_transaction_id)`, and its join carries both keys.

The separate PostgreSQL integration coverage on PR #266 exercises allocation-versus-reversal contention with two independent SQLAlchemy sessions and both queue orders. It also attempts a direct insert into `supplier_payment_reversals` while a reconciliation is active and expects the database guard to reject it. The exact PR #266 head recorded in that PR is `72809c41ff49cf9ffafcf1b747239d228a19edea`; CI run #2488 completed successfully for that exact head.

These checks establish the tested allocation/reversal serialization and the tested rejection of a reversal while an active reconciliation already exists. They do **not**, by themselves, prove serialization of a simultaneous reconciliation-confirmation write against payment reversal. The reconciliation-event writer and its lock order must be inspected, and a two-session race test must be added at that boundary before claiming that guarantee. No new lock or database trigger is inferred from the read-side code.

This distinction is intentional: the worklist and payment read models report persisted state; they are not the authority for concurrent state transitions.


## Reconciliation confirmation versus payment reversal — lock-order audit

The reconciliation lifecycle writer currently acquires the bank-transaction row lock first and the supplier-payment row lock second in both proposal and decision paths. Payment reversal acquires the supplier-payment row lock before reading the latest reconciliation event. The shared supplier-payment row is therefore the serialization point for confirmation versus reversal: if confirmation obtains it first, reversal waits and then observes the committed CONFIRMED event; if reversal obtains it first while the latest event is PROPOSED, the active-reconciliation check rejects reversal and releases the payment lock, after which confirmation can continue. The database reversal guard remains an independent persistence boundary for direct SQL writes.

This is a code-level lock-order analysis, not a concurrency proof. The existing PostgreSQL concurrency test on PR #266 covers allocation versus reversal, while the reconciliation lifecycle test on PR #150 exercises confirmation and reversal sequentially. A dedicated two-session confirmation-versus-payment-reversal race test is still required before claiming that interleaving has been empirically verified. No additional lock or migration is justified by the current inspection alone.
