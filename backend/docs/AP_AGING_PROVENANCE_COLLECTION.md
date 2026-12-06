# AP Aging capture provenance collection

`scripts/capture_ap_aging_provenance.py` collects database name and PostgreSQL
version from the active connection, schema revision from Alembic's
`alembic_version` table, and code revision from the checked-out Git HEAD.

The collector fails if the Alembic revision cannot be read or the checkout is
not a valid Git revision. It does not silently substitute operator-entered
database, schema, or code identifiers.

Fixture revision and cache protocol are intentionally explicit inputs (or
`FIP_AP_AGING_FIXTURE_REVISION` and `FIP_AP_AGING_CACHE_PROTOCOL`). They are
labels, not cryptographic attestations: operators must link them to the
approved fixture build and actual cache procedure. Do not claim full provenance
until those sources are independently controlled.

The collector performs read-only SELECT statements only. It does not create
fixtures, alter schema, or access business rows. Run it only inside the guarded
benchmark workflow and continue treating organization identifiers as sensitive.
