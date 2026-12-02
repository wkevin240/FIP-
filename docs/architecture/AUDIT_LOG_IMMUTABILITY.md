# Audit-log immutability

FIP stores tenant-scoped audit events in `public.audit_logs`. Each append is
serialized by organization and linked to the previous record through the
tenant-local sequence and SHA-256 hash chain. The database must not allow a
historical audit event to be rewritten or removed behind that chain.

## Invariants

- Audit events are appended transactionally with the business state transition
  they describe.
- Existing audit rows cannot be updated or deleted.
- The API runtime does not need `TRUNCATE` on `audit_logs`.
- Corrections are represented by later audit events; historical events are not
  edited in place.

## PostgreSQL enforcement

Migration `20260911_0009` installs row-level BEFORE UPDATE and BEFORE DELETE
triggers on `audit_logs`. Both call
`fip_audit_logs_append_only()` and reject the operation with SQLSTATE
`55000`.

Those row triggers do not fire for `TRUNCATE`. Migration `20261202_0063`
closes that separate statement-level path:

- revoke `TRUNCATE` from `PUBLIC` and the configured API runtime role;
- reject the migration with SQLSTATE `42501` if the runtime can still obtain
  `TRUNCATE` through direct or transitive role membership, including a
  `SET ROLE` path;
- install `trg_audit_logs_no_truncate`, a BEFORE TRUNCATE statement trigger
  that reuses `fip_audit_logs_append_only()` and rejects the operation with
  SQLSTATE `55000`.

The downgrade removes only the statement trigger. It deliberately does not
restore `TRUNCATE` to `PUBLIC` or the runtime role.

## Runtime preflight and verification boundary

The read-only PostgreSQL runtime preflight verifies all three audit-log
immutability triggers: the row-level BEFORE UPDATE and BEFORE DELETE guards,
and the statement-level BEFORE TRUNCATE guard. For each it checks presence,
enabled mode, exact event/row-level definition, absence of filters and
arguments, and the expected SECURITY INVOKER function target. It also checks
the shared function's PL/pgSQL language, zero-argument signature and reviewed
body. Missing or altered guards are critical findings. The preflight is
point-in-time: a superuser can still alter database objects after the check
completes.

The PostgreSQL integration contract checks that the runtime lacks effective
TRUNCATE privilege and attempts TRUNCATE through the CI-only privileged
connection. The database trigger—not merely a permission denial—must reject
that attempt. A separate disposable migration scenario proves that a nested
NOINHERIT role membership with an assumable TRUNCATE grant makes migration
0063 fail without advancing Alembic, then permits the upgrade after the
temporary role membership and grant are removed.

No persistent business rows are created by these proofs. No OHADA, SYSCOHADA
or tax rule is encoded by this persistence control.
