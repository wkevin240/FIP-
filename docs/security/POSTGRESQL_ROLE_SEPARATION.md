# PostgreSQL runtime and migration role separation

## Purpose

FIP must not run its HTTP API with the same PostgreSQL identity that owns
application tables or executes Alembic migrations. An application credential
that owns the immutable close-run tables can retain owner-level powers even
when a migration issues REVOKE UPDATE, DELETE, TRUNCATE; table ownership is
not equivalent to an ordinary table grant.

Use two distinct login roles:

- **fip_user**: API/runtime identity. It performs the DML required by application
  services and can SELECT/INSERT close-run evidence, but it must not own the
  close-run tables or mutate their immutable records.
- **fip_migrator**: deployment-only identity used by Alembic. It owns schema
  objects, can create/alter tables and install triggers, and is not configured
  as the API connection.

The runtime role must not be a member of the migration role or any role that
owns the close-run tables.

## Required runtime boundary

For both fiscal_period_close_runs and fiscal_period_close_run_events, the API
role requires:

| Privilege | Required |
| --- | --- |
| SELECT | Yes |
| INSERT | Yes |
| UPDATE | No |
| DELETE | No |
| TRUNCATE | No |
| Ownership / membership in owner role | No |

The API role must also:

- be neither SUPERUSER nor BYPASSRLS;
- have neither CREATEROLE nor CREATEDB;
- connect directly as POSTGRES_USER (no SET ROLE indirection);
- have USAGE but not CREATE on schema public.

The production application checks these conditions during startup and at
/ready. A violation prevents production startup or returns HTTP 503 from
readiness. This check is intentionally limited to the close-run evidence
boundary; it does not claim that every application table has a complete
least-privilege ACL review.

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

The deployment must ensure that existing application tables and sequences are
owned by fip_migrator, not fip_user. For an existing database, have a DBA
inventory object ownership and ACLs before transferring ownership; do not
blindly run a broad REASSIGN OWNED in a database that contains unrelated
objects.

Migration-created close-run tables explicitly grant SELECT/INSERT to
fip_user and revoke UPDATE/DELETE/TRUNCATE. Those ACLs are effective only
when fip_user is not the owner and cannot assume the owner role. Database
triggers remain a second line of defense for privileged maintenance sessions.

## Application configuration

- API connection: POSTGRES_USER=fip_user and POSTGRES_PASSWORD.
- Alembic connection: POSTGRES_MIGRATION_USER=fip_migrator and
  POSTGRES_MIGRATION_PASSWORD.
- Both use the same server, port and database settings.
- In ENVIRONMENT=production, the settings model requires a distinct
  migration user and password. Alembic uses the migration URI; the API engine
  continues to use the runtime URI.

Keep the migration credentials out of the API deployment if migrations run in
a separate release job. In that deployment model, only the migration job
receives POSTGRES_MIGRATION_USER and POSTGRES_MIGRATION_PASSWORD.

## Verification

The CI PostgreSQL service provisions non-superuser fip_migrator and
fip_user roles. Alembic runs as fip_migrator; integration tests connect as
fip_user. The runtime-role contract checks actual PostgreSQL privileges,
rejects UPDATE/DELETE/TRUNCATE and SET ROLE fip_migrator, and verifies that
the migration owner itself is rejected by the runtime guard.

This proves the configured role boundary in the CI PostgreSQL instance. It
does not prove the production database has been provisioned the same way; the
deployment must use the documented roles and secrets.

## Threat boundary

A PostgreSQL superuser, database administrator, host administrator or
compromised migration credential can still alter database objects and data.
The runtime guard is not a substitute for secret isolation, network controls,
backups, monitoring, independent deployment approvals or privileged-access
management. No database role arrangement can protect data from a malicious
database superuser.
