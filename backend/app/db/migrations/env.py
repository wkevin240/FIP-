import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import settings
from app.db.base import Base
from app.models import (
    Account,
    BalanceSheetAccountMapping,
    BankReconciliationEvent,
    BankReconciliationLedgerLink,
    BankStatementImport,
    BankStatementImportLine,
    BankTransaction,
    Customer,
    CustomerInvoice,
    CustomerInvoiceJournalEntry,
    CustomerReceipt,
    CustomerReceiptAllocation,
    CustomerReceiptAllocationReversal,
    FiscalPeriod,
    FiscalYear,
    JournalEntry,
    JournalEntryLine,
    JournalEntryReversalEvent,
    LedgerPosting,
    Organization,
    OrganizationMembership,
    Permission,
    ProfitabilityAccountMapping,
    Role,
    Supplier,
    SupplierInvoice,
    SupplierInvoiceAccountingCoding,
    SupplierInvoiceAccountingCodingLine,
    SupplierPayment,
    SupplierPaymentAllocation,
    SupplierPaymentReversal,
    TreasuryBankAccount,
    User,
)

config = context.config
config.set_main_option(
    "sqlalchemy.url", settings.migration_async_database_uri.replace("%", "%%")
)

# Make the API identity explicit to migrations that must grant narrowly to runtime.
config.attributes["fip_runtime_role"] = settings.POSTGRES_USER

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    context.configure(
        url=settings.migration_async_database_uri,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    run_migrations_online()
