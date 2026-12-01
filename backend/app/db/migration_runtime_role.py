"""Resolve the configured API database role for Alembic ACL migrations."""

from alembic import op
from sqlalchemy import literal


def configured_runtime_role_sql() -> tuple[str, str, str]:
    """Return the runtime role name, safely quoted identifier and SQL literal.

    The value is injected by migrations/env.py from the same POSTGRES_USER
    setting used by the API. Quoting is delegated to the active PostgreSQL
    dialect; callers must never interpolate an unquoted environment value.
    """
    runtime_role = op.get_context().config.attributes.get("fip_runtime_role")
    if (
        not isinstance(runtime_role, str)
        or not runtime_role
        or runtime_role != runtime_role.strip()
    ):
        raise RuntimeError(
            "Alembic must receive the configured API role through POSTGRES_USER"
        )

    dialect = op.get_bind().dialect
    identifier = dialect.identifier_preparer.quote(runtime_role)
    role_literal = str(
        literal(runtime_role).compile(
            dialect=dialect,
            compile_kwargs={"literal_binds": True},
        )
    )
    return runtime_role, identifier, role_literal
