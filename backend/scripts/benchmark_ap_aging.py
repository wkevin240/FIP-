"""Capture a read-only EXPLAIN ANALYZE plan for the production AP Aging SELECT.

This runner intentionally requires an explicitly named disposable benchmark database.
It never creates fixtures or changes schema/data.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import date
from pathlib import Path

from sqlalchemy import Select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.sql.elements import TextClause

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from app.repositories.supplier_invoice_repository import SupplierInvoiceRepository  # noqa: E402
from scripts.capture_ap_aging_provenance import collect_capture_provenance  # noqa: E402
from scripts.compare_ap_aging_provenance import validate_capture_provenance  # noqa: E402


def validate_benchmark_database_name(database: str | None) -> str:
    """Return the configured database name only when it is explicitly benchmark-scoped."""
    if not database or not (database.endswith("_benchmark") or database.endswith("_bench")):
        raise RuntimeError("Benchmark database name must end with '_benchmark' or '_bench'.")
    return database


def validate_connected_benchmark_database(
    expected_database: str | None,
    connected_database: str | None,
) -> str:
    """Require the server-reported database to be the explicitly configured benchmark target."""
    expected = validate_benchmark_database_name(expected_database)
    connected = validate_benchmark_database_name(connected_database)
    if connected != expected:
        raise RuntimeError(
            "Connected PostgreSQL database does not match the database configured in the benchmark URL."
        )
    return connected


def validate_read_only_transaction_status(read_only: str | None) -> str:
    """Require PostgreSQL to confirm that the current transaction is read-only."""
    if read_only != "on":
        raise RuntimeError("PostgreSQL did not confirm a read-only transaction.")
    return read_only


def validate_capture_provenance_consistency(
    provenance: dict,
    *,
    database: str,
    postgresql_version: str,
    organization_id: str,
    as_of_date: date,
) -> None:
    """Require complete provenance and consistency with independently observed capture facts."""
    try:
        validated = validate_capture_provenance(provenance)
    except ValueError:
        raise RuntimeError("Capture provenance is incomplete or malformed.") from None

    expected = {
        "database": database,
        "postgresql_version": postgresql_version,
        "organization_id": organization_id,
        "as_of_date": as_of_date.isoformat(),
    }
    mismatches = [
        field for field, value in expected.items()
        if validated[field] != value
    ]
    if mismatches:
        raise RuntimeError(
            "Capture provenance conflicts with independently observed capture facts: "
            + ", ".join(mismatches)
        )


def build_parameterized_explain(statement: Select) -> tuple[TextClause, dict]:
    """Wrap a SQLAlchemy statement without embedding tenant/date bind values in SQL or artifacts."""
    compiled = statement.compile(dialect=postgresql.dialect(paramstyle="named"))
    explain_sql = (
        "EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS, VERBOSE, FORMAT JSON) "
        + str(compiled)
    )
    return text(explain_sql), dict(compiled.params)


def write_private_json(output: str | Path, payload: dict) -> None:
    """Serialize first, then exclusively create a private artifact without overwriting."""
    serialized = json.dumps(payload, indent=2, default=str) + "\n"
    path = Path(output)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(serialized)


def benchmark_url() -> str:
    if os.getenv("FIP_ALLOW_AP_AGING_BENCHMARK") != "YES":
        raise RuntimeError("Set FIP_ALLOW_AP_AGING_BENCHMARK=YES after confirming the target is disposable.")
    raw_url = os.getenv("FIP_AP_AGING_BENCHMARK_DATABASE_URL")
    if not raw_url:
        raise RuntimeError("FIP_AP_AGING_BENCHMARK_DATABASE_URL is required.")
    validate_benchmark_database_name(make_url(raw_url).database)
    return raw_url


async def run(organization_id: str, as_of_date: date, output: str | None) -> dict:
    database_url = benchmark_url()
    engine = create_async_engine(database_url, pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            async with connection.begin():
                await connection.execute(text("SET TRANSACTION READ ONLY"))
                safety = (
                    await connection.execute(
                        text("SELECT current_database(), current_setting('transaction_read_only'), version()")
                    )
                ).one()
                database_name, read_only, server_version = safety
                expected_database = make_url(database_url).database
                validate_connected_benchmark_database(expected_database, database_name)
                validate_read_only_transaction_status(read_only)

                # Provenance is collected in the same read-only transaction as EXPLAIN.
                # Missing Alembic/fixture/cache metadata aborts the capture before a plan is emitted.
                provenance = await collect_capture_provenance(
                    connection,
                    organization_id=organization_id,
                    as_of_date=as_of_date,
                )

                validate_capture_provenance_consistency(
                    provenance,
                    database=database_name,
                    postgresql_version=server_version,
                    organization_id=organization_id,
                    as_of_date=as_of_date,
                )

                repository = SupplierInvoiceRepository(connection)  # builder performs no I/O
                statement = repository.build_approved_exposure_aging_statement(
                    organization_id=organization_id,
                    as_of_date=as_of_date,
                )
                explain_statement, parameters = build_parameterized_explain(statement)
                plan = (
                    await connection.execute(explain_statement, parameters)
                ).scalar_one()
                table_stats = (
                    await connection.execute(
                        text(
                            """
                            SELECT relname, n_live_tup
                            FROM pg_stat_user_tables
                            WHERE relname IN (
                                'supplier_invoices',
                                'supplier_payment_allocations',
                                'supplier_payments',
                                'supplier_payment_reversals',
                                'suppliers'
                            )
                            ORDER BY relname
                            """
                        )
                    )
                ).mappings().all()

                result = {
                    "provenance": provenance,
                    "database": database_name,
                    "postgresql_version": server_version,
                    "transaction_read_only": read_only,
                    "as_of_date": as_of_date.isoformat(),
                    "table_estimated_live_rows": [dict(row) for row in table_stats],
                    "plan": plan,
                }
        if output:
            write_private_json(output, result)
        return result
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--organization-id", required=True)
    parser.add_argument("--as-of-date", required=True, type=date.fromisoformat)
    parser.add_argument("--output", required=True, help="Required private JSON artifact path; raw plans are never written to stdout.")
    args = parser.parse_args()
    asyncio.run(run(args.organization_id, args.as_of_date, args.output))


if __name__ == "__main__":
    main()
