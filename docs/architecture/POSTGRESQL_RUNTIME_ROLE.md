# PostgreSQL runtime and migration role separation

## Purpose

FIP uses two database identities with different trust levels:

- `fip_user`: API/runtime identity. It performs application DML but does not
  own application objects and cannot run schema DDL.
- `fip_migrator`: Alembic identity. It owns the `public` application schema
  and the objects created by migrations. It is a non-superuser and is used
  only by deployment/maintenance jobs. The database itself remains owned by a
  separate DBA/platform role.

The API engine uses `POSTGRES_USER` and `POSTGRES_PASSWORD`. Alembic uses
`POSTGRES_MIGRATION_USER` and `POSTGRES_MIGRATION_PASSWORD`. The API process
must not receive the migration credentials; the migration process does not
need the runtime password. The production API can start without migration
variables, while the production Alembic URL rejects a missing migration
identity or a username equal to the runtime role.

## Fresh database provisioning

Create credentials in a secret manager and provision the roles through a DBA
connection. Do not commit passwords or reuse the CI-only values below. The
database itself should remain owned by the DBA/platform role; neither
application login should own it.

The following is a template for an already-created `fip_db` database:

```sql
CREATE ROLE fip_migrator LOGIN
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
  PASSWORD '<migration-secret>';

CREATE ROLE fip_user LOGIN
  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS
  PASSWORD '<runtime-secret>';

ALTER SCHEMA public OWNER TO fip_migrator;
GRANT CONNECT ON DATABASE fip_db TO fip_migrator, fip_user;
REVOKE CREATE ON DATABASE fip_db FROM PUBLIC, fip_user;
GRANT USAGE ON SCHEMA public TO fip_user;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;

ALTER DEFAULT PRIVILEGES FOR ROLE fip_migrator IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO fip_user;
ALTER DEFAULT PRIVILEGES FOR ROLE fip_migrator IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO fip_user;
```

The migration role must own `public` and the objects created by migrations,
but does not need database ownership or CREATEDB. The runtime role must not
own the database, schema, relations or functions, and must not be a member of
the migration-owner role.

## Existing database migration

Do not simply change the application password or rename the old role. If the
old `fip_user` owns the database or application objects, a DBA must transfer
ownership before applying migration `20261201_0058`. Review the object list
first, then use an approved maintenance window. A typical sequence for an
installation where the old runtime role owns all FIP objects is:

```sql
ALTER DATABASE fip_db OWNER TO <approved-database-owner-role>;
ALTER SCHEMA public OWNER TO fip_migrator;
REASSIGN OWNED BY fip_user TO fip_migrator;
ALTER ROLE fip_user NOSUPERUSER NOCREATEDB NOCREATEROLE
  NOREPLICATION NOBYPASSRLS;
REVOKE fip_migrator FROM fip_user;
REVOKE CREATE ON DATABASE fip_db FROM PUBLIC, fip_user;
```

Run that only as a database administrator after confirming the target role
and object inventory. Reassignment changes ownership; it is not a harmless
grant. Then configure separate secret scopes:

- API process: `POSTGRES_USER=fip_user`,
  `POSTGRES_PASSWORD=<runtime-secret>`.
- Alembic job: `POSTGRES_MIGRATION_USER=fip_migrator`,
  `POSTGRES_MIGRATION_PASSWORD=<migration-secret>`.

The API must never receive the migration password, and the migration job does
not need the runtime password. Remove any other runtime-role memberships that
grant ownership, DDL or elevated privileges before applying the migration.

## Enforced boundary

Migration `20261201_0058` fails closed unless:

- the runtime role is a non-superuser login without CREATEDB, CREATEROLE,
  REPLICATION or BYPASSRLS;
- Alembic runs as a distinct, non-superuser role that owns the application
  schema but is not a database superuser;
- the runtime role is not the database/schema/object owner and is not a member
  of the migration role or another elevated role;
- the runtime role cannot create database/schema objects;
- close-run and close-run-event tables grant only SELECT and INSERT to the
  runtime role, with no UPDATE, DELETE, TRUNCATE, REFERENCES or TRIGGER
  privilege.

Existing operational tables receive SELECT/INSERT/UPDATE/DELETE and sequences
receive USAGE/SELECT. New objects created by the migration owner inherit those
DML grants through default privileges. The Alembic version table remains
unavailable to the runtime role.

The PostgreSQL integration contract connects as `fip_user`, checks effective
privileges and ownership, and attempts UPDATE, DELETE, TRUNCATE and
`ALTER TABLE ... DISABLE TRIGGER ALL` against both close-evidence tables.
Those operations must fail with SQLSTATE `42501`. Existing close-run API
contracts prove that the runtime role can still create, read and append valid
evidence through the application workflow.

This boundary protects against compromise of the ordinary API credential. It
does not protect against a PostgreSQL superuser or a trusted database owner;
those remain privileged infrastructure actors and must be controlled through
separate credentials, audit and operational access policy.

## Downgrade policy

The migration's downgrade intentionally does not widen privileges. Removing a
schema revision must not restore PUBLIC access or make the API role an object
owner. Default DML grants remain in place so a later schema re-upgrade remains
usable by the runtime identity.
