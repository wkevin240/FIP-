# PostgreSQL runtime and migration role separation

## Purpose

FIP must not run its HTTP API with the same PostgreSQL identity that owns
application objects or executes Alembic migrations. An application credential
that owns an object can retain owner-level powers even when a migration issues
REVOKE statements; ownership is not equivalent to an ordinary object grant.

Use two distinct login roles:

- **Configured runtime role**: API/runtime identity selected by `POSTGRES_USER`
  (default: `fip_user`). It performs the DML required by application services
  and can SELECT/INSERT close-run evidence, but it must not own application
  objects or be able to assume an owner role.
- **fip_migrator**: deployment-only identity used by Alembic. It owns schema
  objects, can create/alter database objects and install triggers, and is not
  configured as the API connection.

The runtime role must not be a member of the migration role or any role that
owns application objects. `fip_user` is the default/example name, not a fixed
schema requirement. CI deliberately uses `fip_runtime_ci` to prove that grants
follow the configured `POSTGRES_USER` value.

## Required runtime boundary

The production guard inspects the current database and the `public` schema.

The API role must:

- connect directly as `POSTGRES_USER` (no `SET ROLE` indirection);
- be a LOGIN role, but neither SUPERUSER nor BYPASSRLS;
- have neither CREATEROLE, CREATEDB nor REPLICATION;
- not be a member (directly or indirectly) of a role with any of those elevated
  attributes;
- not own the current database or schema `public`, and not be able to CREATE
  databases, schemas or objects in `public`;
- not own, or be able to assume the owner of, any public table, partitioned
  table, view, materialized view, foreign table, index, sequence, routine or
  type.

For both `fiscal_period_close_runs` and
`fiscal_period_close_run_events`, the API role additionally requires:

| Privilege | Required |
| --- | --- |
| SELECT | Yes |
| INSERT | Yes |
| UPDATE at table or column level | No |
| DELETE | No |
| TRUNCATE | No |
| TRIGGER | No |
| Ownership / membership in owner role | No |

For public sequences, the runtime role may use and read sequence values, but
must not have UPDATE (which would allow `setval`).

Close-run creation, approval and final closure serialize on the
`fiscal_periods` row. The service and database triggers acquire that period
row lock before reading or appending close-run evidence. They deliberately do
not issue `SELECT ... FOR UPDATE` against the immutable close-run registers:
PostgreSQL requires UPDATE privilege for that row-lock mode, which would
undermine the read/append-only ACL boundary. A PostgreSQL integration contract
checks that the runtime role is denied those row-lock queries while the
complete close workflow continues to run.

The production application checks these conditions during startup and at
`/ready`. A violation prevents production startup or returns HTTP 503 from
readiness. The guard is intentionally an operational safety check; it does not
replace a DBA review of all effective grants, extensions, or objects outside
the `public` schema.

## Provisioning example

Run role provisioning as a database administrator, substituting strong
secrets through the deployment secret manager. Do not commit passwords.

~~~sql
CREATE ROLE fip_migrator LOGIN PASSWORD '<migration-secret>'
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
CREATE ROLE fip_user LOGIN PASSWORD '<runtime-secret>'
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;

GRANT CONNECT ON DATABASE fip_db TO fip_migrator, fip_user;
GRANT CREATE ON DATABASE fip_db TO fip_migrator;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO fip_migrator;
GRANT USAGE ON SCHEMA public TO fip_user;

ALTER DEFAULT PRIVILEGES FOR ROLE fip_migrator IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO fip_user;
ALTER DEFAULT PRIVILEGES FOR ROLE fip_migrator IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO fip_user;
ALTER DEFAULT PRIVILEGES FOR ROLE fip_migrator
    REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
~~~

The deployment must ensure that existing application objects are owned by
`fip_migrator`, not `fip_user`. For an existing database, have a DBA inventory
object ownership and ACLs before transferring ownership; do not blindly run a
broad `REASSIGN OWNED` in a database that contains unrelated objects.

For an existing dedicated FIP database, provision runtime grants on the
already-created application tables and sequences only after reviewing the
per-table contract. Do not apply broad grants to a shared database. The
close-run register is a deliberate exception: its ACL must remain
SELECT/INSERT only, so any bulk DML grant must be followed by explicit revokes
on both close-run tables.

Migration-created close-run tables explicitly grant SELECT/INSERT to the
configured runtime role (`POSTGRES_USER`) and revoke UPDATE/DELETE/TRUNCATE.
Those ACLs are effective only when the runtime role is not the owner and cannot
assume the owner role. Column-level
UPDATE and TRIGGER grants are also rejected by the runtime guard. Database
triggers remain a second line of defense for privileged maintenance sessions.

## Application configuration

- API connection: `POSTGRES_USER=<runtime-role>` and `POSTGRES_PASSWORD`;
  the default runtime-role value is `fip_user`.
- Alembic connection: `POSTGRES_MIGRATION_USER=fip_migrator` and
  `POSTGRES_MIGRATION_PASSWORD`.
- Both use the same server, port and database settings.
- The production API process requires only the runtime credentials.
  Do not provide migration credentials to the API deployment when migrations
  run as a separate release job.
- Alembic resolves `migration_async_database_uri` and fails closed in
  production if either migration credential is absent. The migration job must
  provide both credentials, and the migration login must differ from
  `POSTGRES_USER`.

Keep migration credentials out of the API deployment if migrations run in a
separate release job. In that deployment model, only the migration job
receives `POSTGRES_MIGRATION_USER` and `POSTGRES_MIGRATION_PASSWORD`.

## Verification

The CI PostgreSQL service provisions non-superuser `fip_migrator` and
`fip_runtime_ci` roles. Alembic runs as `fip_migrator`; integration tests connect
as the configured `fip_runtime_ci` runtime role. The runtime-role contract checks actual PostgreSQL ownership
and privileges, rejects UPDATE/DELETE/TRUNCATE/DDL against protected evidence,
rejects schema creation and `SET ROLE fip_migrator`, and verifies that the
migration owner itself is rejected by the runtime guard. Unit tests cover
indirect owner membership, elevated-role membership, database ownership,
column-level UPDATE and sequence UPDATE.

This proves the configured role boundary in the CI PostgreSQL instance. It
does not prove the production database has been provisioned the same way; the
deployment must use the documented roles and secrets.

The multi-connection integration tests commit short-lived tenant fixtures so
independent runtime connections can observe the same rows. Their cleanup uses
a separate CI-only DBA identity (`POSTGRES_CLEANUP_USER` /
`POSTGRES_CLEANUP_PASSWORD`) to remove only the generated tenant after the
assertions. The API/runtime connection remains `fip_runtime_ci` in CI; the cleanup
credential is not configured in the application process or production
deployment. If the cleanup identity is absent, those committed-fixture tests
are skipped rather than leaving committed test data behind.


## Existing-database pre-deployment preflight

Before pointing an API deployment at an existing PostgreSQL database, run the
read-only inventory with the same runtime credentials that the API will use:

```bash
python -m app.db.runtime_role_preflight --format text
python -m app.db.runtime_role_preflight --format json
python -m app.db.runtime_role_preflight --format json --strict
```

The command starts a read-only transaction, applies a 15-second statement
timeout, reads PostgreSQL catalogs and rolls the transaction back. It never
creates roles, changes ownership, issues GRANT/REVOKE, runs DDL or writes
business data. It does not accept migration credentials and never prints
connection passwords.

The inventory covers every non-system schema in the current database, not
only `public`. It reports:

- runtime/session identity and elevated role attributes or memberships;
- database and schema ownership plus effective CREATE privileges;
- relation, routine, type and extension ownership;
- effective TRUNCATE/TRIGGER rights on relations and UPDATE rights on sequences;
- direct EXECUTE privileges on trigger-only entry points, which are critical findings;
- dangerous default ACL grants to the runtime role or PUBLIC;
- effective default EXECUTE grants for future functions/procedures, including PostgreSQL's
  built-in PUBLIC EXECUTE default when no global function default ACL exists;
- executable SECURITY DEFINER routines plus trigger/event-trigger functions reachable through runtime DML, with unsafe function-level search paths classified as critical; and
- the SELECT/INSERT-only contract for both close-run evidence tables.

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | No critical findings; in strict mode, no warnings either |
| `1` | One or more critical findings, or (with `--strict`) one or more warnings |
| `2` | The inventory could not be collected (connection/configuration/query error) |

The default mode preserves the discovery workflow: warnings are printed but do
not fail the command. Use `--strict` in a release/deployment gate. Strict mode
does not whitelist warning codes or suppress findings; every warning blocks
until its underlying database condition is resolved and the preflight is rerun.
Migration `20261201_0059` removes the future-function PUBLIC EXECUTE default for
the dedicated Alembic login. The CI workflow now runs the strict command
directly, so any remaining warning or critical finding fails the job. Unit
tests separately verify that strict mode returns 1 when a warning is present.

A `PASS_WITH_WARNINGS` result is not an automatic approval. In particular,
review every future-function EXECUTE grant and every executable
SECURITY DEFINER routine. If `pg_catalog` is explicitly listed, it must
appear first; PostgreSQL searches it before the configured path when omitted.
The path must put `pg_temp` explicitly last; `public`, `$user`, and other
`pg_*` schemas are rejected. Custom schemas in the path still require review
of all CREATE grants and the function body.

Migration `20261201_0059` applies the global default-privilege revoke while
running as the current Alembic migration login. The migration refuses to
run through `SET ROLE` or under a superuser, CREATEDB, CREATEROLE, REPLICATION
or BYPASSRLS identity. It deliberately does not use an `IN SCHEMA` revoke: PostgreSQL adds per-schema defaults to global defaults,
so a schema-scoped REVOKE cannot cancel the built-in or previously configured
global PUBLIC EXECUTE grant. The migration also revokes PUBLIC EXECUTE from
all trigger entry points owned by the migration login and the seven
non-trigger helper routines called by invoker-context database triggers. The
API receives no EXECUTE grant on trigger entry points; it receives EXECUTE only
on those seven helper signatures. The target role is passed from the API's
`POSTGRES_USER` setting through Alembic's environment configuration and is
quoted as a PostgreSQL identifier; it is not hard-coded to a particular role
name. The migration fails closed if that runtime role is missing, equals the
migration identity, or has elevated role attributes. CI deliberately uses the
non-default name `fip_runtime_ci` so a regression to a hard-coded role is
exercised by the full PostgreSQL suite.

The shared Alembic helper rejects empty or whitespace-padded role names, NUL
characters, and names that exceed the active PostgreSQL dialect's identifier
byte limit. It quotes the role separately as an SQL identifier and as an SQL
string literal; migrations fail closed rather than relying on PostgreSQL's
identifier truncation. Existing triggers continue to fire under
the runtime role, as exercised by the PostgreSQL integration suites. The
migration does not grant EXECUTE broadly on all routines. The Python service, API and
repository layers were inspected for direct calls to these helpers; no direct
application calls were found. New helper routines used by a trigger or by
application SQL must receive an explicit, reviewed runtime grant.

The migration is intentionally monotonic: its downgrade reasserts the
least-privilege ACL policy rather than restoring PUBLIC EXECUTE. Rolling back
application code must not silently widen database function access.

After migration `20261201_0059` is applied to the same database and by the
same login that creates application routines, a clean CI database must pass
the strict preflight. Existing-database warnings remain blocking and require
DBA review; no warning allowlist is used. The preflight itself remains
read-only and never generates or applies corrective SQL.

A future-function EXECUTE finding describes the default applied to objects
created later; it does not by itself assert that an existing routine is
currently exposed. Existing executable SECURITY DEFINER routines are assessed
separately from their actual ACL and function-level configuration. SECURITY
DEFINER trigger functions are also inspected when attached to a table on which
the runtime role has INSERT, UPDATE or DELETE; enabled event-trigger functions
are inspected even though they are not directly callable by the runtime role.

The preflight is a current-database inventory, not a complete infrastructure
security assessment. It does not inspect server-level configuration, secrets,
network policy, backups, host access, objects hidden outside the current
database, or the trustworthiness of a superuser/migration credential. The
production startup/readiness guard remains a separate fail-closed control.

## Threat boundary

A PostgreSQL superuser, database administrator, host administrator or
compromised migration credential can still alter database objects and data.
The runtime guard does not protect against a malicious database superuser. It
is not a substitute for secret isolation, network controls, backups, monitoring,
independent deployment approvals or privileged-access management.


## PostgreSQL references

The default-function ACL calculation follows PostgreSQL 15's documented
semantics: a global default ACL replaces the built-in default, while a
per-schema default ACL adds to the global or built-in default. The built-in
default grants EXECUTE on newly created functions and procedures to PUBLIC.

- [ALTER DEFAULT PRIVILEGES](https://www.postgresql.org/docs/15/sql-alterdefaultprivileges.html)
- [pg_default_acl catalog](https://www.postgresql.org/docs/15/catalog-pg-default-acl.html)
- [Writing SECURITY DEFINER functions safely](https://www.postgresql.org/docs/15/sql-createfunction.html#SQL-CREATEFUNCTION-SECURITY)

The search-path policy follows the PostgreSQL 15 guidance to exclude schemas
writable by untrusted users and explicitly place `pg_temp` last. PostgreSQL
implicitly searches `pg_catalog` before the configured path when it is not
listed; if it is listed explicitly, this preflight requires it to be first.


The trigger inventory is conservative but not a full call-graph analysis: it
covers enabled event triggers and table triggers attached to relations on
which the runtime role has direct DML privileges. It does not prove that every
indirect DDL/DML path reachable through other SECURITY DEFINER routines has
been enumerated.


## End-to-end quoted runtime-role migration contract

CI provisions a second, isolated PostgreSQL database and a runtime login whose
name contains spaces, an embedded double quote and an apostrophe. The test
database is separate from the normal integration database; it contains no
customer, supplier, journal, payment or other business fixtures.

Alembic applies the complete migration history to that database while
`POSTGRES_USER` is set to the quoted runtime identity and the migration
connection remains `fip_migrator`. This exercises both SQLAlchemy's URL
construction for a non-trivial username and the migration helper's separate
SQL-identifier and SQL-string-literal quoting through the real ACL migrations
(including the close-run and trigger-helper grants).

The existing PostgreSQL runtime-role and read-only preflight contracts then
run against the quoted identity. They verify the connected role, the
SELECT/INSERT-only close-run ACL, the seven explicit trigger-helper EXECUTE
grants, denial of direct execution on trigger entry points, and a clean
read-only preflight. The strict preflight and `alembic check` are also run
against this second database.

The migration-role probe function used by the existing contract is created
inside a transaction that is rolled back. No business records are inserted.
This CI scenario validates migration and privilege behavior in an isolated
PostgreSQL 15 database; it does not establish that any external staging or
production database has the same configuration.


## Forward repair for databases that already applied legacy ACL migrations

Revision `20261201_0060` repairs the direct grants left by earlier versions of
revisions `20261201_0049`, `20261201_0050` and `20261201_0059`. Those
earlier versions granted close-run evidence access and trigger-helper
`EXECUTE` to the conventional role `fip_user`, even when the deployment
later configured a different `POSTGRES_USER`.

The forward repair uses the runtime identity supplied to Alembic and:

- resets the two fiscal-period close evidence tables to the exact runtime
  contract: `SELECT` and `INSERT`, with no other direct table privileges;
- reasserts `EXECUTE` on the seven reviewed invoker-context trigger helpers
  for the configured runtime role, and revokes `PUBLIC EXECUTE` on those
  helpers; and
- when `fip_user` exists but is no longer `POSTGRES_USER`, removes its
  direct privileges on those two tables and its direct `EXECUTE` grants on
  those seven functions.

The migration does not revoke grants from `fip_user` when it remains the
configured runtime identity. It does not change unrelated objects, schemas,
roles or business records.

The migration fails closed if the old `fip_user` role is privileged, inherits
migration/runtime privileges, is being used as the migration identity, or
owns one of the ACL repair targets. It also refuses the repair when the
configured runtime role is a direct or indirect member of `fip_user`.
Depending on the membership's INHERIT behavior, the runtime could inherit the
legacy grants automatically or assume the legacy role with `SET ROLE`.
Revoking grants from `fip_user` alone is therefore insufficient to prove
that the runtime cannot exercise privileges unrelated to the two repaired
tables and seven helper functions. A DBA must review and remove the membership
before retrying. In the other failure cases, a DBA must
review and transfer the affected ownership or role memberships before
retrying. The migration does not perform automatic ownership transfers: doing
so without an inventory could change the authority boundary for unrelated
objects.

CI exercises this membership guard against the isolated PostgreSQL database:
it temporarily grants `fip_user` to the quoted runtime login, asserts that
revision `20261201_0060` fails with the specific membership finding and that
the Alembic version remains at `20261201_0059`, then revokes the temporary
membership and proves the forward repair succeeds.

The downgrade is intentionally monotonic and reasserts the repaired policy;
it never restores the old `fip_user` grants.

CI verifies the forward-repair path in a disposable PostgreSQL 15 database:
it downgrades to revision `20261201_0059`, recreates the legacy direct ACL
shape for `fip_user`, asserts that the configured runtime has lost those
permissions and the legacy role has them, then upgrades to head. The
PostgreSQL contract checks the effective privileges of both roles, and the
strict read-only preflight plus `alembic check` must pass after repair. This
proves the migration path against the simulated legacy ACL state; it does not
prove that an external staging or production database has matching ownership,
membership or grant history. Run the preflight and review the migration
failure conditions against each existing database before deployment.


## Treasury source-trigger drift detection

The read-only runtime preflight now checks the PostgreSQL catalog state of the
eight integrity triggers protecting the four Treasury source tables and the
immutable identity fields of bank-account profiles:

- row-level BEFORE UPDATE/DELETE guards on bank-account configuration, imports,
  transactions and import lines;
- statement-level BEFORE TRUNCATE guards on all four tables.

For each required trigger, the preflight verifies that it exists, is enabled
for ordinary application sessions (tgenabled = O) or always enabled
(tgenabled = A), and still carries the exact expected event/row-level bits
from pg_trigger.tgtype. It also verifies the expected public trigger-function
name, trigger return type and SECURITY INVOKER mode. For the three shared
guard functions installed by migrations `20261129_0032` and `20261202_0061`,
it additionally checks the PL/pgSQL language, zero-argument signature and
normalized `pg_proc.prosrc` against the reviewed migration body. Whitespace
differences are ignored; changes to executable source are critical findings.
This detects a same-name no-op replacement that trigger metadata alone cannot
detect. A missing trigger, a disabled trigger (D), a replica-only trigger (R),
a changed event definition, function target/security mode, language,
signature or body is a critical finding. The catalog check also requires
zero UPDATE-column filters (`pg_trigger.tgattr`), no WHEN predicate
(`pg_trigger.tgqual IS NULL`), and no trigger arguments
(`tgnargs = 0` and an empty `tgargs` byte string). This prevents a
same-name trigger with the same event bit mask and function from silently
running only for selected UPDATE columns or only when a predicate is true.
The preflight remains read-only: it reports drift and never attempts to
recreate, replace or enable a trigger.

The PostgreSQL integration contract temporarily disables one TRUNCATE guard
and separately replaces its function body with a no-op while preserving the
trigger target, language, signature and SECURITY INVOKER mode. Both mutations
are performed with the CI-only privileged cleanup identity, checked through
the configured runtime login, and restored in finally cleanup paths. These
checks change only CI catalog metadata; they create no accounting, payment or
bank-statement business rows.

This check is deliberately scoped to the four Treasury source tables above.
It is not a catalog-wide assertion that every append-only table in FIP has
all of its guards enabled. It is a point-in-time preflight: a superuser can
still alter a function or disable a trigger after the check has completed.



## Ledger-posting TRUNCATE protection

The append-only row triggers installed by migration `20260912_0010` reject
UPDATE and DELETE on `ledger_postings`, but PostgreSQL `TRUNCATE` is a
separate statement-level operation and does not fire those row triggers.

Migration `20261202_0062` therefore revokes TRUNCATE from PUBLIC and the
configured API runtime role, rejects any direct or transitive role-membership
path that would let the runtime assume a role with TRUNCATE, and installs
`trg_ledger_postings_no_truncate`. The trigger rejects even a privileged
TRUNCATE attempt with SQLSTATE `55000`. Downgrade removes the trigger but
does not restore the privilege.

The read-only preflight verifies the ledger trigger's presence, enabled mode,
BEFORE/TRUNCATE event mask, absence of filters and arguments, expected
SECURITY INVOKER function target, PL/pgSQL language, zero-argument signature
and reviewed function body. A missing or altered guard is a critical finding.
The PostgreSQL contract checks the runtime's effective TRUNCATE privilege,
exercises the trigger through the CI-only privileged connection, and
temporarily disables the trigger to prove that preflight detects the drift.

This extends the integrity check to the ledger-posting TRUNCATE path only; it
is not a catalog-wide audit of every append-only table in FIP. The check is
point-in-time and cannot prevent a superuser from changing database objects
after preflight has completed.

PostgreSQL reference: [pg_trigger catalog](https://www.postgresql.org/docs/15/catalog-pg-trigger.html).

## Audit-log TRUNCATE protection

The tenant audit chain is append-only at the row level: migration
`20260911_0009` rejects UPDATE and DELETE on `public.audit_logs`. Those
row triggers do not fire for PostgreSQL `TRUNCATE`.

Migration `20261202_0063` revokes TRUNCATE from PUBLIC and the configured
runtime role, rejects any direct or transitive role-membership path that
would let the runtime assume a role with TRUNCATE, and installs
`trg_audit_logs_no_truncate`. It reuses the existing
`fip_audit_logs_append_only()` function, which rejects the statement with
SQLSTATE `55000`. Downgrade removes the trigger but does not restore the
privilege.

The read-only preflight verifies all three audit-log immutability
triggers: the row-level BEFORE UPDATE and BEFORE DELETE guards and the
statement-level BEFORE TRUNCATE guard. It checks each trigger's presence,
enabled mode, exact event/row-level definition, absence of filters and
arguments, expected SECURITY INVOKER function target, and the shared
function's PL/pgSQL language, zero-argument signature and reviewed body.
PostgreSQL integration tests verify the runtime has no effective TRUNCATE
privilege, exercise the statement trigger with the CI-only privileged
connection, and temporarily disable a row trigger or replace the shared
function body to prove preflight detects drift.

This is a targeted audit-log persistence control, not a catalog-wide
append-only certification. It is point-in-time and cannot prevent a
superuser from changing database objects after preflight completes.

