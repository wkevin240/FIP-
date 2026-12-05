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

## Behavioral evidence already present

The PostgreSQL integration contract `test_supplier_invoice_api_preserves_workflow_and_tenant_boundary` exercises the AP Aging query through the API and repository. On the current AP test branch it verifies:

- active allocations reduce the approved invoice exposure while allocations belonging to reversed payments remain historical and do not reduce exposure;
- fully settled invoices contribute no aging row;
- a different organization sees an empty aging result and cannot read the other organization's invoice;
- cross-supplier and cross-currency allocations are rejected by PostgreSQL inside savepoints, after which the surrounding transaction and aging endpoint remain usable;
- all eight due-date points (due today, 1, 30, 31, 60, 61, 90, and 91 days overdue) land in the expected five buckets, with bucket totals conserved;
- one supplier's XAF and EUR exposures remain separate rows;
- a second allocation that would cumulatively exceed an approved invoice is rejected by the database guard, only the first allocation remains persisted, and the aggregate retains the expected exposure with an over-allocation count of zero.

The positive `overallocated_invoice_count` branch is defensive under the current write-time trigger: this integration test deliberately verifies the reachable invariant and does not manufacture a corrupt state by disabling constraints. Testing a restored legacy-corruption state requires a separately reviewed restoration/repair fixture.

These are repository-level test assertions, not a substitute for reporting the exact-head CI result. Before relying on this evidence, verify that the named test is present at the reviewed commit and cite the workflow run for that exact SHA.

## Remaining performance evidence

AP Aging still lacks a reproducible representative-volume query-plan assessment. The benchmark must capture the exact repository-generated statement and parameters, PostgreSQL version, schema revision, cardinalities, distribution, cache protocol, planning/execution time, buffer activity, and raw JSON plan. Compare result rows, all five bucket amounts, and integrity counters before comparing performance.

Do not claim AP Aging performance is validated until the benchmark has been run on a disposable PostgreSQL database and its artifacts are retained. No production database or production business data is required for this assessment.
