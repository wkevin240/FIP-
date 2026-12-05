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
  --output ap-aging-plan.json
```

The runner requires the explicit opt-in and a database name ending in `_benchmark` or `_bench`. It starts a PostgreSQL read-only transaction, verifies PostgreSQL reports `transaction_read_only=on`, builds the production repository statement, and captures `EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS, VERBOSE, FORMAT JSON)`. The JSON includes server version, database name, as-of date, estimated live row counts from `pg_stat_user_tables`, and the raw plan.

These safeguards reduce accidental writes; they do not prove that a database is disposable. The operator remains responsible for verifying the target, fixture provenance, and access controls before setting the opt-in. The runner does not seed data, collect exact business totals, or compare baseline/candidate outputs. Do not run it against production.
