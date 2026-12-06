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

Call `SupplierInvoiceRepository.build_approved_exposure_aging_statement(organization_id, as_of_date)` to obtain the exact production `Select` without executing it. Compile that object with the PostgreSQL dialect to capture SQL and bound parameters. The API execution path calls this same builder through `aggregate_approved_exposure_aging`; do not duplicate or manually rewrite the query in a benchmark. Preserve parameter types, especially UUID/text identifiers and dates. A unit contract verifies the tenant/date bind values and the required query guards.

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
1. the baseline and candidate use the same PostgreSQL version, schema, fixture cardinalities, parameters, and cache conditions;
2. result rows and every bucket amount are identical between baseline and candidate;
3. integrity counters are identical, including invalid allocations and over-allocations;
4. tenant and currency isolation remain covered by behavioral tests;
5. the measured improvement is repeatable and outweighs write/storage cost of any proposed index.

Do not add an index solely because a plan contains a sequential scan. Do not optimize away integrity checks or the reversal exclusion to improve elapsed time.

## Outstanding behavioral evidence

A query-plan result does not replace PostgreSQL behavioral contracts. Before treating AP Aging as complete, the integration suite should independently cover:
- every SQL bucket boundary (due today, 1, 30, 31, 60, 61, and 90/91 days overdue);
- at least two currencies in the same supplier result set, without cross-currency addition;
- a fully settled invoice;
- an over-allocation;
- a cross-supplier and cross-currency allocation rejected by database constraints;
- a reversed payment whose historical allocation remains stored but does not reduce exposure;
- organization isolation.

The AP Aging integration contract and unit tests on the dependent branches cover the listed reversal, tenant, currency, settlement, boundary, and allocation-write protections. Confirm the exact base/head dependency and exact-head CI run before claiming those tests validate a candidate benchmark branch; do not infer coverage from this checklist.

## Statement-capture implementation

The repository exposes `build_approved_exposure_aging_statement(organization_id, as_of_date)` as a pure statement-construction method. It performs no database I/O. The normal aggregate method executes the statement returned by this builder, so SQL capture and production execution share one query definition.

The statement-builder contract test compiles the returned object with the PostgreSQL dialect and checks the organization/date bind parameters, reversal exclusion, tenant guards, five bucket aliases, and integrity counter. This proves construction and SQL shape only; it does not prove query performance or PostgreSQL execution.

A benchmark runner must still execute EXPLAIN against a disposable PostgreSQL database with approved performance-only fixtures. Keep generated benchmark fixtures separate from business records, and retain raw JSON plans plus environment metadata as artifacts.

## Guarded runner

The repository includes `backend/scripts/benchmark_ap_aging.py`. It does not create fixtures or mutate schema/data. Prepare a disposable benchmark database yourself using the project's reviewed migrations and approved performance-only fixtures, then provide an organization present in that database.

Example (run from `backend/`):

```bash
export FIP_AP_AGING_BENCHMARK_DATABASE_URL='postgresql+asyncpg://.../fip_benchmark'
export FIP_ALLOW_AP_AGING_BENCHMARK=YES
python scripts/benchmark_ap_aging.py \
  --organization-id '<benchmark-organization-id>' \
  --as-of-date 2026-12-05 \
  --output /restricted/benchmark-artifacts/ap-aging-plan.json
```

The runner requires the explicit opt-in and a configured database name ending in `_benchmark` or `_bench`. Before running EXPLAIN, it collects provenance in the same read-only transaction: database and PostgreSQL version from the connected server, schema revision from `alembic_version`, and code revision from the checked-out Git HEAD. It also requires `FIP_AP_AGING_FIXTURE_REVISION` and `FIP_AP_AGING_CACHE_PROTOCOL`; these are operator-supplied labels, not cryptographic attestations. If either is missing or the Alembic revision cannot be read, the capture aborts before EXPLAIN. The resulting artifact stores this metadata under `provenance`. Before EXPLAIN, the runner cross-checks the provenance database, PostgreSQL version, organization, and as-of date against the independently observed connection facts and CLI arguments; any mismatch aborts the capture. This prevents internally contradictory artifacts, but does not attest operator-supplied fixture/cache labels. It compiles the statement with named bind parameters and passes the values separately to PostgreSQL; tenant identifiers and dates are not inlined into the captured SQL text. PostgreSQL's verbose plan may still expose parameter-derived constants in filter or output expressions, so treat the entire JSON plan as sensitive; restrict access and redact it before sharing. The parameter mapping is also sensitive and is not written to the output. After connecting, it also verifies that `current_database()` exactly matches the database name parsed from the configured URL, rechecks the suffix against the server-reported identity, and verifies PostgreSQL reports `transaction_read_only=on`. This catches URL/proxy/routing mistakes where the connection lands on a differently named database. It then builds the production repository statement and captures `EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS, VERBOSE, FORMAT JSON)`. The JSON includes server version, database name, as-of date, estimated live row counts from `pg_stat_user_tables`, and the raw plan. The CLI requires `--output`; it never prints the raw plan to stdout, where shell history, CI logs, or process supervisors could retain sensitive plan details. Store the destination in a restricted directory and preserve the file's owner-only permissions.

These safeguards reduce accidental writes; they do not prove that a database is disposable. The operator remains responsible for verifying the target, fixture provenance, and access controls before setting the opt-in. The runner does not seed data, collect exact business totals, or compare baseline/candidate outputs. Do not run it against production.

## Exact result-equivalence gate

`backend/scripts/compare_ap_aging_results.py` provides a deterministic, database-independent comparison for two captured AP Aging row sets. It compares the composite identity (`supplier_id`, `currency_code`) and every returned financial field: the five aging buckets and `overallocated_invoice_count`. Row order is ignored; duplicate identities, missing required fields, null/non-finite amounts, booleans used as numbers, invalid integrity counts, and any unrecognized result field fail closed. Rejecting unknown fields is important: if a future query adds a financial bucket or integrity metric, an older comparator must not silently ignore it and declare the captures equivalent.

The integrity counter is checked for integrality using Decimal's integral-value operation rather than modulo, avoiding dependence on the active Decimal precision context for very large integer values. No arbitrary business maximum is imposed by this comparison utility. The comparator uses decimal arithmetic and exact equality. It does not apply tolerances, aggregate across currencies, fabricate inputs, query PostgreSQL, or prove that either capture came from a particular database or code revision. Capture provenance and environment equivalence must be established separately before interpreting a successful comparison as evidence. Difference reports intentionally contain only the mismatched field names: supplier identifiers, currency codes, and baseline/candidate monetary values are omitted so routine logs and CI output do not disclose financial details. Validation errors follow the same rule: they identify the row position and field, never the rejected identity or submitted value. Operators needing row-level investigation must use the restricted source artifacts under the applicable access controls; do not add sensitive values to ordinary comparison output.

Unit tests cover order independence, decimal normalization, bucket/counter drift, missing/added groups, malformed result rows, and rejection of unrecognized result fields. They also assert that invalid-row errors do not disclose identities or values. These tests validate the comparator contract only; they are not substitutes for comparing two real captures from the same approved benchmark dataset.

## Capture provenance gate

`backend/scripts/compare_ap_aging_provenance.py` validates the metadata required before two captures may be treated as comparable. It requires exact, non-empty, trimmed values for database, PostgreSQL version, schema revision, application code revision, organization, as-of date, approved fixture revision, and cache protocol. The `as_of_date` must also parse as a real calendar date and use canonical `YYYY-MM-DD` ISO form; timestamps, locale-formatted dates, impossible dates, and non-canonical representations are rejected. A difference in any field blocks comparability.

Difference reports disclose only the names of mismatched fields, not their values. The benchmark runner applies the same complete-field validator immediately after collection and before executing EXPLAIN; missing, non-string, empty, or whitespace-padded values in any of the eight fields abort the capture, including schema/code/fixture/cache metadata that is not duplicated elsewhere in the top-level artifact. This is a defense-in-depth check and does not turn operator-supplied fixture/cache labels into attestations. Database and organization identifiers can be sensitive and must not be copied into routine comparison logs. This is deliberately a validator, not an attestation mechanism: it does not discover or prove the values supplied by an operator. Capture tooling must record these values from their authoritative sources before the gate can be meaningful. In particular, a manually typed revision or fixture label is not proof of provenance. Do not treat a passing metadata comparison as evidence of financial equivalence; run the exact result comparator as a separate gate after obtaining both real captures.

The unit tests use explicitly labeled contract values to exercise validation behavior only. They are not benchmark captures and do not represent business data.
