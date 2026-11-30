"""Index customer receipts for tenant-scoped bank matching previews.

Revision ID: 20261129_0035
Revises: 20261129_0034
"""

from typing import Sequence, Union

from alembic import op


revision: str = "20261129_0035"
down_revision: Union[str, None] = "20261129_0034"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_customer_receipts_org_currency_date_amount",
        "customer_receipts",
        ["organization_id", "currency_code", "receipt_date", "amount"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_customer_receipts_org_currency_date_amount",
        table_name="customer_receipts",
    )
