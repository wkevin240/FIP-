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

## Behavioral evidence inventory

The current PostgreSQL API contract in `backend/tests/integration/test_supplier_invoice_api_postgres.py` exercises the aggregate against a real PostgreSQL session and currently demonstrates:
- an active allocation reduces invoice exposure;
- an allocation whose payment has a reversal row remains in history but does not reduce exposure;
- a fully allocated approved invoice is omitted from the exposure result;
- a different organization receives no rows for the same report request;
- the database rejects cross-supplier and cross-currency allocation attempts.

The SQL compilation test in `backend/tests/unit/test_supplier_invoice_aging_query_shape.py` additionally guards the tenant, reversal, supplier, currency, grouping, and bucket-expression shape. It is not behavioral PostgreSQL evidence.

The following items remain distinct gaps and must not be inferred from the checks above:
- behavioral assertions for all eight date points: due today, 1, 30, 31, 60, 61, 90, and 91 days overdue;
- an aggregate result containing at least two currencies for the same supplier, with exact per-currency totals;
- a persisted over-allocation reaching the aggregate integrity counter (the normal database constraints should reject invalid writes, so this requires a deliberately isolated constraint-bypass fixture or a lower-level controlled test, never a production mutation);
- a representative-volume query-plan assessment with captured PostgreSQL version, schema revision, cardinalities, parameters, and cache protocol.

Before treating AP Aging as complete, add and run explicit tests for those gaps. Report the exact test names and exact-head CI run that have actually executed; do not infer coverage from this checklist.

## Query-plan evidence retention

Store the raw JSON plan and its capture metadata together. The metadata must identify the exact commit, migration/schema revision, PostgreSQL major/minor version, fixture-generation procedure, row counts, bound parameter types, and cache protocol. Redact credentials and tenant identifiers. A plan without this metadata is not reproducible evidence.
