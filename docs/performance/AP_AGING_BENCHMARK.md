# AP Aging benchmark operations

## Purpose and safety boundary

`scripts/benchmark_ap_aging.py` captures a PostgreSQL `EXPLAIN ANALYZE` plan
for the approved supplier-invoice exposure aging query. It is an operational
diagnostic, not an accounting report and not a source of posting decisions.

The runner is deliberately read-only:

- It requires explicit opt-in with `FIP_ALLOW_AP_AGING_BENCHMARK=YES`.
- The configured database name must end in `_benchmark` or `_bench`.
- After connecting, it checks that PostgreSQL reports the expected database
  and confirms `transaction_read_only = on`.
- It does not create fixtures, alter schema, or write business records.
- The output path is mandatory. The query plan is never printed to stdout.

Do not point this tool at a production database. A read-only transaction does
not make production benchmarking operationally harmless: `EXPLAIN ANALYZE`
executes the SELECT and can consume CPU, memory, I/O, and database connections.
Use a disposable benchmark database with representative, authorized data and
coordinate resource-intensive runs with the database operator.

## Invocation

Run from the `backend/` directory after installing the project dependencies
and applying the required migrations to the disposable benchmark database:

```bash
export FIP_ALLOW_AP_AGING_BENCHMARK=YES
export FIP_AP_AGING_BENCHMARK_DATABASE_URL='postgresql+asyncpg://USER:PASSWORD@HOST/DATABASE_benchmark'
python -m scripts.benchmark_ap_aging \
  --organization-id '<organization-id>' \
  --as-of-date YYYY-MM-DD \
  --output /secure/private-path/ap-aging-plan.json
```

On PowerShell, set the environment variables with `$env:NAME = 'value'` and
invoke the same Python module. Do not commit the generated JSON artifact or
paste its contents into tickets: plans can disclose schema details, relation
names, parameter-derived context, and operational characteristics.

## Artifact publication guarantees

The writer serializes before touching the filesystem, creates an exclusive
same-directory temporary file with owner-only permissions, flushes and fsyncs
the file, and publishes with a hard link so an existing destination is not
overwritten. On POSIX it fsyncs the containing directory after publication
and again after removing the temporary name.

The destination directory must therefore be writable and on a filesystem that
supports hard links. On filesystems/platforms where the required operation is
unsupported, the command fails rather than falling back to a non-atomic
publication method. Protect the output directory and retain artifacts only
according to the organization's data-retention policy.

## Validation scope

Unit tests cover query parameterization, database-name/read-only guards, and
artifact publication failure paths. CI success does not constitute a live
PostgreSQL performance result. A meaningful performance comparison requires
the same database snapshot, PostgreSQL version, configuration, organization,
and as-of date; record those conditions separately when comparing plans.
