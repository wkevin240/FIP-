"""Merge the Accounts Payable and Treasury migration histories.

Revision ID: 20261130_0039
Revises: 20261130_ap_0037, 20261129_0038

The AP and Treasury vertical slices were developed from the shared financial
kernel in parallel. This no-op revision joins their schema histories so a
database upgraded to head contains both domains and has one Alembic head.
"""

from typing import Sequence, Union


revision: str = "20261130_0039"
down_revision: Union[str, Sequence[str], None] = (
    "20261130_ap_0037",
    "20261129_0038",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # All schema changes are performed by the two parent revisions.
    pass


def downgrade() -> None:
    # The merge revision adds no schema objects; downgrade follows both parents.
    pass
