# PostgreSQL runtime and migration role separation

## Purpose

FIP must not run its HTTP API with the same PostgreSQL identity that owns
application objects or executes Alembic migrations. An application credential
that owns an object can retain owner-level powers even when a migration issues
REVOKE statements; ownership is not equivalent to an ordinary object grant.

Use two distinct login roles:

- **fip_user**: API/runtime identity. It performs the DML required by application
  services and can SELECT/INSERT close-run evidence, but it must not own
  application objects or be able to assume an owner role.
- **fip_migrator**: deployment-only identity used by Alembic. It owns schema
  objects, can create/alter database objects and install triggers, and is not
  configured as the API connection.

The runtime role must not be a member of the migration role or any role that
owns application objects.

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

Migration-created close-run tables explicitly grant SELECT/INSERT to
`fip_user` and revoke UPDATE/DELETE/TRUNCATE. Those ACLs are effective only
when `fip_user` is not the owner and cannot assume the owner role. Column-level
UPDATE and TRIGGER grants are also rejected by the runtime guard. Database
triggers remain a second line of defense for privileged maintenance sessions.

## Application configuration

- API connection: `POSTGRES_USER=fip_user` and `POSTGRES_PASSWORD`.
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
`fip_user` roles. Alembic runs as `fip_migrator`; integration tests connect
as `fip_user`. The runtime-role contract checks actual PostgreSQL ownership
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
assertions. The API/runtime connection remains `fip_user`; the cleanup
credential is not configured in the application process or production
deployment. If the cleanup identity is absent, those committed-fixture tests
are skipped rather than leaving committed test data behind.

## Threat boundary

A PostgreSQL superuser, database administrator, host administrator or
compromised migration credential can still alter database objects and data.
The runtime guard does not protect against a malicious database superuser. It
is not a substitute for secret isolation, network controls, backups, monitoring,
independent deployment approvals or privileged-access management.
