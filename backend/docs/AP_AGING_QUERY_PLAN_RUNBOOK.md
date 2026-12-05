# AP Aging PostgreSQL query-plan runbook

## Purpose

This runbook defines how to collect reproducible query-plan evidence for the supplier payable aging aggregate. It does not prescribe indexes: index changes must be justified by an observed plan and measured workload.

## Safety boundary

- Run the assessment against a disposable PostgreSQL database with a schema and data volume representative of the intended workload.
- Do not run `EXPLAIN ANALYZE` against production as part of routine investigation: it executes the statement.
- Do not copy production business records into a developer environment. Use approved, anonymized or generated performance fixtures that are clearly separated from business records.
- Record PostgreSQL version, schema revision, row counts, data distribution, cache state, and query parameters with every result.
- Keep organization and currency predicates unchanged. Never remove tenant predicates to make a benchmark easier.

## Capture the statement

Capture the exact SQL and bound parameters emitted by the repository method `aggregate_approved_exposure_aging` for a fixed organization and `as_of_date`. Use the SQLAlchemy statement from the repository rather than rewriting the joins by hand. Preserve parameter types, especially UUID/text identifiers and dates.

The statement being measured must be the production query shape, including:
- the allocation aggregate grouped by organization and invoice;
- the allocation aggregate restricted to approved invoices before grouping, so draft/rejected invoice allocations do not enter the report's working set;
- the reversal anti-match;
- tenant-scoped joins to payment, invoice, and supplier;
- supplier/currency grouping;
- all five due-date bucket expressions;
- integrity counters for invalid and over-allocated allocations.

## Explain without executing

First inspect the planner's estimate without executing the query:

```sql
EXPLAIN (VERBOSE, COSTS, SETTINGS, FORMAT JSON)
<exact captured SELECT>;
```

Review:
- estimated rows at each join and aggregate;
- sequential scans versus index scans;
- join algorithms and join order;
- sort/hash aggregate memory estimates;
- row-estimate errors relative to known fixture cardinalities;
- whether organization and status predicates are applied early.

A sequential scan is not automatically a defect. On small tables it may be the correct plan.

## Measure on the disposable benchmark database

Only after confirming that the database is disposable and the query is read-only, run:

```sql
EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS, VERBOSE, FORMAT JSON)
<exact captured SELECT>;
```

Repeat under documented cold-cache and warm-cache conditions where feasible. Do not compare timings from different PostgreSQL versions, hardware, data volumes, or cache conditions as if they were equivalent.

Record actual versus estimated rows, execution time, shared hit/read blocks, temporary I/O, sort/hash spills, and planning time. Keep the raw JSON plan as a CI artifact or attach it to the engineering issue; do not paste credentials or sensitive bind values into the artifact.

## Acceptance criteria

A performance change is justified only when:
1. the baseline and candidate use the same PostgreSQL version, schema, fixture cardinalities, parameters, and cache protocol;
2. result rows and every bucket amount are identical between baseline and candidate;
3. integrity counters are identical, including invalid allocations and over-allocations;
4. tenant and currency isolation remain covered by behavioral tests;
5. the measured improvement is repeatable and outweighs write/storage cost of any proposed index.

Do not add an index solely because a plan contains a sequential scan. Do not optimize away integrity checks or the reversal exclusion to improve elapsed time.

## Outstanding behavioral evidence

A query-plan result does not replace PostgreSQL behavioral contracts. Before treating AP Aging as complete, the integration suite should independently cover:
- every SQL bucket boundary (due today, 1, 30, 31, 60, 61, 90, and 91 days overdue);
- at least two currencies in the same supplier result set, without cross-currency addition;
- a fully settled invoice;
- an over-allocation;
- a cross-supplier and cross-currency allocation rejected by database constraints;
- a reversed payment whose historical allocation remains stored but does not reduce exposure;
- organization isolation.

The existing API contract `test_supplier_invoice_api_preserves_workflow_and_tenant_boundary` verifies the database-level cumulative-allocation guard: after a first 150.00 allocation against an approved 200.00 invoice, a second 150.00 allocation is rejected inside a savepoint. The test confirms that only the first allocation persists, the aggregate reports no over-allocated invoice, and the aging endpoint remains available. This is the reachable invariant under the current database trigger; it does **not** exercise the defensive `overallocated_invoice_count > 0` branch. Reaching that branch would require a separately reviewed legacy-corruption/repair fixture or a controlled database-state restoration, not disabling constraints in this integration contract. Report the exact test and exact-head CI run that have actually executed; do not infer coverage from this checklist.
