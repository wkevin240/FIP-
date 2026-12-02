# Ledger immutability

`ledger_postings` is the authoritative persisted representation of posted accounting movements. The application model already treats these rows as immutable; the database now enforces the same boundary.

## Invariant

A ledger posting is created from a posted journal line and cannot subsequently be updated or deleted. Corrections must therefore be represented by a new accounting transaction (for example, a reversal) rather than mutation of historical posting data.

## Enforcement

Migration `20260912_0010` installs two PostgreSQL `BEFORE` row triggers on `ledger_postings`:

- `trg_ledger_postings_no_update`
- `trg_ledger_postings_no_delete`

Both invoke `fip_ledger_postings_append_only()` and reject the mutation with SQLSTATE `55000`.

Those row-level triggers do not fire for `TRUNCATE`. Migration `20261202_0062` closes that separate statement-level path:

- revoke `TRUNCATE` from `PUBLIC` and the configured API runtime role;
- reject the migration if the runtime can still obtain `TRUNCATE` through a direct or transitive role membership (including a `SET ROLE` path);
- install `trg_ledger_postings_no_truncate`, a `BEFORE TRUNCATE FOR EACH STATEMENT` trigger that rejects the operation with SQLSTATE `55000`.

The downgrade removes the statement trigger and its function but deliberately does not restore `TRUNCATE` to `PUBLIC` or the runtime role. The API does not require that privilege.

The read-only PostgreSQL runtime preflight verifies all three ledger immutability triggers: the row-level BEFORE UPDATE and BEFORE DELETE guards, and the statement-level BEFORE TRUNCATE guard. For each trigger it checks presence, enabled mode, exact event/row-level definition, absence of column/WHEN filters and arguments, the expected public SECURITY INVOKER function target, PL/pgSQL language, zero-argument signature and reviewed function body. This is a point-in-time check; a superuser can still alter database objects after preflight completes.

This is a persistence invariant, not a regulatory classification. No OHADA or tax rule is encoded by these migrations.

## Verification

The PostgreSQL integration suite verifies the existing UPDATE/DELETE protections, confirms the runtime role has no `TRUNCATE` privilege, and attempts `TRUNCATE` through the CI-only privileged connection to prove that the trigger—not merely a permission denial—rejects it. The preflight integration test temporarily disables the trigger in a disposable CI database, verifies a critical finding through the runtime identity, and re-enables it in cleanup.

These tests do not create persistent accounting entries or business data. The existing ledger mutation fixture is rollback-scoped. A skipped PostgreSQL integration test is not treated as a successful proof.
