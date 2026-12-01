# Production database identities

The API and Alembic jobs use separate secret scopes.

- `backend.env.example` is for the API process. It contains only the runtime
  database identity.
- `migrations.env.example` is for the controlled migration job. It contains
  only the migration identity and does not require the runtime database
  password.

Provision `fip_user` as a non-owner runtime login and `fip_migrator` as a
non-superuser owner of the FIP `public` schema. The database itself remains
owned by the DBA/platform role. Apply the DBA bootstrap and existing-database
ownership-transfer procedures in
[PostgreSQL runtime-role separation](../../docs/architecture/POSTGRESQL_RUNTIME_ROLE.md)
before applying migration `20261201_0058`.

Do not combine the two example files into one API environment. Keep the
migration secret available only to the migration/maintenance job. The
migration intentionally fails closed when the role/ownership boundary is not
satisfied; it does not silently demote roles or transfer ownership.
