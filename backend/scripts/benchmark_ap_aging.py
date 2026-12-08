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
import tempfile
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


def build_parameterized_explain(statement: Select) -> tuple[TextClause, dict]:
    """Wrap a SQLAlchemy statement without embedding tenant/date bind values in SQL or artifacts."""
    compiled = statement.compile(dialect=postgresql.dialect(paramstyle="named"))
    explain_sql = (
        "EXPLAIN (ANALYZE, BUFFERS, WAL, SETTINGS, VERBOSE, FORMAT JSON) "
        + str(compiled)
    )
    return text(explain_sql), dict(compiled.params)


def write_private_json(output: str | Path, payload: dict) -> None:
    """Atomically publish a private JSON artifact without overwriting an existing path."""
    serialized = json.dumps(payload, indent=2, default=str) + "\n"
    path = Path(output)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary_path = Path(temporary_name)
    active_error: BaseException | None = None
    try:
        # mkstemp creates the temporary file exclusively with owner-only access.
        try:
            stream = os.fdopen(descriptor, "w", encoding="utf-8")
        except BaseException as setup_error:
            try:
                os.close(descriptor)
            except OSError as close_error:
                # Descriptor cleanup is secondary: retain the stream-setup
                # failure so callers can diagnose why publication never began.
                setup_error.add_note(
                    f"Temporary artifact descriptor close also failed: {close_error!r}"
                )
            raise
        with stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())

        # A hard link publishes the fully-written inode atomically and fails
        # when the destination already exists; unlike lstat()+unlink(), this
        # does not expose a partially-written destination or a cleanup race.
        os.link(temporary_path, path)
        # Persist the destination entry before removing the temporary name.
        _fsync_directory(path.parent)
    except BaseException as exc:
        active_error = exc
        raise
    finally:
        temporary_name_removed = False
        try:
            temporary_path.unlink()
            temporary_name_removed = True
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            if active_error is None:
                raise
            # Do not replace the write/publication failure with a secondary
            # cleanup error. Keep the original exception as the primary cause.
            active_error.add_note(
                f"Temporary benchmark artifact cleanup also failed: {cleanup_error!r}"
            )

        # The first directory fsync makes publication durable. Removing the
        # temporary hard-link name is a second directory mutation and needs
        # its own sync if we want successful cleanup to be durable as well.
        if temporary_name_removed:
            try:
                _fsync_directory(path.parent)
            except OSError as cleanup_sync_error:
                if active_error is None:
                    raise
                active_error.add_note(
                    "Temporary benchmark artifact cleanup directory sync also failed: "
                    f"{cleanup_sync_error!r}"
                )


def _fsync_directory(directory: Path) -> None:
    """Persist directory-entry changes on POSIX filesystems that support it."""
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(directory, flags)
    active_error: BaseException | None = None
    try:
        os.fsync(descriptor)
    except BaseException as exc:
        active_error = exc
        raise
    finally:
        try:
            os.close(descriptor)
        except OSError as close_error:
            if active_error is None:
                raise
            active_error.add_note(
                f"Directory descriptor close also failed: {close_error!r}"
            )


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
    parser.add_argument("--output", required=True, help="Private JSON artifact path; raw query plans are never written to stdout.")
    args = parser.parse_args()
    asyncio.run(run(args.organization_id, args.as_of_date, args.output))


if __name__ == "__main__":
    main()
