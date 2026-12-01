import pytest
from sqlalchemy.dialects import postgresql

from app.db.migration_runtime_role import render_runtime_role_sql


@pytest.fixture
def postgres_dialect():
    return postgresql.dialect()


@pytest.mark.parametrize(
    ("role_name", "expected_identifier", "expected_literal"),
    [
        ("fip_runtime_ci", "fip_runtime_ci", "'fip_runtime_ci'"),
        ("select", '"select"', "'select'"),
        ('fip"runtime', '"fip""runtime"', "'fip\"runtime'"),
        ("fip runtime", '"fip runtime"', "'fip runtime'"),
        ("fip' runtime", '"fip\\' runtime"', "'fip'' runtime'"),
    ],
)
def test_runtime_role_is_quoted_for_identifier_and_literal_contexts(
    postgres_dialect,
    role_name,
    expected_identifier,
    expected_literal,
):
    name, identifier, role_literal = render_runtime_role_sql(
        role_name,
        postgres_dialect,
    )

    assert name == role_name
    assert identifier == expected_identifier
    assert role_literal == expected_literal


def test_runtime_role_quoting_prevents_identifier_injection(postgres_dialect):
    role_name = 'fip"; DROP ROLE fip_migrator; --'

    _, identifier, role_literal = render_runtime_role_sql(
        role_name,
        postgres_dialect,
    )

    assert identifier == '"fip""; DROP ROLE fip_migrator; --"'
    assert role_literal == "'fip\"; DROP ROLE fip_migrator; --'"


@pytest.mark.parametrize(
    "role_name",
    [
        None,
        "",
        "   ",
        " fip_runtime",
        "fip_runtime ",
        "fip\\x00runtime",
    ],
)
def test_invalid_runtime_role_names_fail_closed(postgres_dialect, role_name):
    with pytest.raises(RuntimeError):
        render_runtime_role_sql(role_name, postgres_dialect)


def test_runtime_role_name_is_rejected_before_postgresql_truncation(postgres_dialect):
    too_long_ascii = "r" * (postgres_dialect.max_identifier_length + 1)
    too_long_utf8 = "é" * ((postgres_dialect.max_identifier_length // 2) + 1)

    for role_name in (too_long_ascii, too_long_utf8):
        assert len(role_name.encode("utf-8")) > postgres_dialect.max_identifier_length
        with pytest.raises(RuntimeError, match="byte limit"):
            render_runtime_role_sql(role_name, postgres_dialect)


def test_runtime_role_acl_helper_rejects_non_postgresql_dialects():
    from sqlalchemy.dialects import sqlite

    with pytest.raises(RuntimeError, match="require PostgreSQL"):
        render_runtime_role_sql("fip_runtime_ci", sqlite.dialect())
