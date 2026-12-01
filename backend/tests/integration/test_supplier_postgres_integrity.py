import os

import asyncpg
import pytest


async def _connect() -> asyncpg.Connection | None:
    server = os.getenv("POSTGRES_SERVER")
    if not server:
        return None
    return await asyncpg.connect(
        host=server,
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        user=os.getenv("POSTGRES_USER", "fip_user"),
        password=os.getenv("POSTGRES_PASSWORD", "fip_password"),
        database=os.getenv("POSTGRES_DB", "fip_db"),
    )


@pytest.mark.asyncio
async def test_supplier_postgres_constraints_and_index_are_deployed() -> None:
    connection = await _connect()
    if connection is None:
        pytest.skip("PostgreSQL integration environment is not configured")
    try:
        table = await connection.fetchrow(
            """
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = 'suppliers'
            """
        )
        assert table is not None

        constraints = await connection.fetch(
            """
            SELECT conname, contype::text AS contype, convalidated
            FROM pg_constraint
            WHERE conrelid = 'public.suppliers'::regclass
            """
        )
        definitions = {row["conname"]: row for row in constraints}
        required = {
            "uq_supplier_organization_code": "u",
            "uq_supplier_organization_tax_id": "u",
            "ck_suppliers_code_not_blank": "c",
            "ck_suppliers_code_no_whitespace": "c",
            "ck_suppliers_code_canonical": "c",
            "ck_suppliers_legal_name_not_blank": "c",
        }
        for name, constraint_type in required.items():
            assert name in definitions, f"missing PostgreSQL constraint: {name}"
            assert definitions[name]["contype"] == constraint_type
            assert definitions[name]["convalidated"] is True

        # information_schema.key_column_usage hides constraints on tables the
        # runtime role does not own. Read PostgreSQL's public catalog instead.
        foreign_keys = await connection.fetch(
            """
            SELECT source_attribute.attname AS column_name,
                   target_relation.relname AS referenced_table,
                   target_attribute.attname AS referenced_column
              FROM pg_constraint AS constraint_row
              JOIN pg_class AS source_relation
                ON source_relation.oid = constraint_row.conrelid
              JOIN pg_namespace AS source_namespace
                ON source_namespace.oid = source_relation.relnamespace
              JOIN pg_class AS target_relation
                ON target_relation.oid = constraint_row.confrelid
              JOIN LATERAL unnest(constraint_row.conkey)
                   WITH ORDINALITY AS source_key(attnum, position) ON TRUE
              JOIN LATERAL unnest(constraint_row.confkey)
                   WITH ORDINALITY AS target_key(attnum, position)
                ON target_key.position = source_key.position
              JOIN pg_attribute AS source_attribute
                ON source_attribute.attrelid = source_relation.oid
               AND source_attribute.attnum = source_key.attnum
              JOIN pg_attribute AS target_attribute
                ON target_attribute.attrelid = target_relation.oid
               AND target_attribute.attnum = target_key.attnum
             WHERE constraint_row.contype = 'f'
               AND source_namespace.nspname = 'public'
               AND source_relation.relname = 'suppliers'
             ORDER BY source_attribute.attnum
            """
        )
        assert {
            (row["column_name"], row["referenced_table"], row["referenced_column"])
            for row in foreign_keys
        } == {
            ("created_by", "users", "id"),
            ("organization_id", "organizations", "id"),
            ("updated_by", "users", "id"),
        }

        index = await connection.fetchrow(
            """
            SELECT indexdef FROM pg_indexes
            WHERE schemaname = 'public' AND tablename = 'suppliers'
              AND indexname = 'ix_suppliers_organization_active_code'
            """
        )
        assert index is not None
        assert '(organization_id, is_active, code)' in index["indexdef"]
    finally:
        await connection.close()
