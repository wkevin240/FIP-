# AP Aging provenance schema contract

The provenance comparator accepts exactly these eight metadata keys:

- `database`
- `postgresql_version`
- `schema_revision`
- `code_revision`
- `organization_id`
- `as_of_date`
- `fixture_revision`
- `cache_protocol`

Every value must be a non-empty, trimmed string. `as_of_date` must be a real
calendar date in canonical `YYYY-MM-DD` form. `code_revision` must be a
lowercase hexadecimal Git object ID between 7 and 64 characters, matching the
collector's accepted `git rev-parse` output contract.

Unknown keys and non-string keys are rejected before set-based schema checks.
This ordering matters for arbitrary `Mapping` implementations: a malformed
mapping may yield an unhashable key, which must still produce the validator's
controlled `ValueError` rather than leaking an incidental `TypeError`.

This is intentional fail-closed behavior: a newly introduced provenance
attribute must not be silently ignored by an older comparator. Add a new field
to `PROVENANCE_FIELDS`, update the capture producer and all relevant tests, and
document its authoritative source before relying on it for comparability.

This strict schema does not attest values. In particular, fixture revision and
cache protocol remain operator-supplied labels until a separate mechanism
establishes their provenance. A syntactically valid Git object ID is also only
a recorded identifier; it does not prove that the corresponding source tree
was used to produce a capture. The collector refuses to record `HEAD` when
`git status --porcelain --untracked-files=all` reports staged, unstaged, or
untracked files. Git command errors, missing executables, and timeouts also
abort collection with a controlled error: failure to inspect repository state
must never be interpreted as a clean tree. Ignored files are not reported by
this check; the benchmark environment must still control ignored
runtime/configuration inputs separately. Do not treat schema validation as
cryptographic integrity or as evidence that two benchmark environments are
equivalent.

The validator reports field names only. Do not add submitted values, credentials,
tenant identifiers, or financial data to routine validation errors.
