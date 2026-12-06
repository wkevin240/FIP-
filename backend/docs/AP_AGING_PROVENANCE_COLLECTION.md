# AP Aging capture provenance collection

`scripts/capture_ap_aging_provenance.py` collects database name and PostgreSQL
version from the active connection, schema revision from Alembic's
`alembic_version` table, and code revision from the checked-out Git HEAD.

The collector validates operator-supplied organization, fixture and cache
labels before database I/O. It rejects non-date reference values (including
timestamps) and rejects NULL, non-text, empty or whitespace-padded database,
server-version and Alembic values returned by PostgreSQL. Missing or malformed
authoritative facts fail closed; they are never converted to strings such as
`"None"` and presented as valid provenance.

Fixture revision and cache protocol are intentionally explicit inputs (or
`FIP_AP_AGING_FIXTURE_REVISION` and `FIP_AP_AGING_CACHE_PROTOCOL`). They are
labels, not cryptographic attestations: operators must link them to the
approved fixture build and actual cache procedure. Do not claim full provenance
until those sources are independently controlled.

The collector performs read-only SELECT statements only. It does not create
fixtures, alter schema, or access business rows. Run it only inside the guarded
benchmark workflow and continue treating organization identifiers as sensitive.
