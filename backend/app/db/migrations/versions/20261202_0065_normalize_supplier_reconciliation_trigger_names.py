"""Use explicit PostgreSQL-safe names for supplier reconciliation triggers.

Revision ID: 20261202_0065
Revises: 20261202_0064

Migration 0041 declared two trigger identifiers longer than PostgreSQL's
63-byte identifier limit. PostgreSQL silently truncated those names. Rename
the stored identifiers to explicit, stable names without changing trigger
definitions or behavior.
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261202_0065"
down_revision: Union[str, None] = "20261202_0064"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TRIGGER
            trg_supplier_payment_bank_reconciliation_ledger_link_z_cross_do
        ON public.supplier_payment_bank_reconciliation_ledger_links
        RENAME TO trg_supplier_recon_ledger_link_cross_domain_guard
        """
    )
    op.execute(
        """
        ALTER TRIGGER
            trg_supplier_payment_bank_reconciliation_ledger_links_no_trunca
        ON public.supplier_payment_bank_reconciliation_ledger_links
        RENAME TO trg_supplier_recon_ledger_links_no_truncate
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TRIGGER trg_supplier_recon_ledger_link_cross_domain_guard
        ON public.supplier_payment_bank_reconciliation_ledger_links
        RENAME TO trg_supplier_payment_bank_reconciliation_ledger_link_z_cross_do
        """
    )
    op.execute(
        """
        ALTER TRIGGER trg_supplier_recon_ledger_links_no_truncate
        ON public.supplier_payment_bank_reconciliation_ledger_links
        RENAME TO trg_supplier_payment_bank_reconciliation_ledger_links_no_trunca
        """
    )
