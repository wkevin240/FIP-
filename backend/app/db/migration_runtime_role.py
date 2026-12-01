"""Resolve and safely quote the configured API database role for Alembic ACL migrations."""

from alembic import op
from sqlalchemy import literal
from sqlalchemy.engine.interfaces import Dialect


def render_runtime_role_sql(
    runtime_role: object,
    dialect: Dialect,
) -> tuple[str, str, str]:
    """Return a role name, safely quoted SQL identifier and SQL string literal.

    PostgreSQL identifiers are byte-limited. Reject overlong names before the
    server can silently truncate them and cause a grant to target another role.
    """
    if (
        not isinstance(runtime_role, str)
        or not runtime_role
        or runtime_role != runtime_role.strip()
    ):
        raise RuntimeError(
            "Alembic must receive the configured API role through POSTGRES_USER"
        )
    if "\x00" in runtime_role:
        raise RuntimeError("POSTGRES_USER cannot contain a NUL character")
    if dialect.name != "postgresql":
        raise RuntimeError("Runtime-role ACL migrations require PostgreSQL")

    max_identifier_length = dialect.max_identifier_length
    if (
        max_identifier_length is not None
        and len(runtime_role.encode("utf-8")) > max_identifier_length
    ):
        raise RuntimeError(
            "POSTGRES_USER exceeds the PostgreSQL identifier byte limit "
            f"({max_identifier_length})"
        )

    identifier = dialect.identifier_preparer.quote(runtime_role)
    role_literal = str(
        literal(runtime_role).compile(
            dialect=dialect,
            compile_kwargs={"literal_binds": True},
        )
    )
    return runtime_role, identifier, role_literal


def configured_runtime_role_sql() -> tuple[str, str, str]:
    """Resolve POSTGRES_USER from Alembic config and render safe SQL forms."""
    runtime_role = op.get_context().config.attributes.get("fip_runtime_role")
    return render_runtime_role_sql(runtime_role, op.get_bind().dialect)
