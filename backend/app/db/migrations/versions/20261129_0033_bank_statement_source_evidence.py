"""Preserve the original bytes of new bank statement imports.

Revision ID: 20261129_0033
Revises: 20261129_0032
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261129_0033"
down_revision: Union[str, None] = "20261129_0032"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "bank_statement_imports",
        sa.Column("source_content", sa.LargeBinary(), nullable=True),
    )
    op.add_column(
        "bank_statement_imports",
        sa.Column("source_size_bytes", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        "ck_bank_statement_imports_source_evidence_integrity",
        "bank_statement_imports",
        "(source_content IS NULL AND source_size_bytes IS NULL) OR "
        "(source_content IS NOT NULL AND source_size_bytes = octet_length(source_content) "
        "AND source_size_bytes > 0 AND source_size_bytes <= 5242880)",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_bank_statement_imports_source_evidence_integrity",
        "bank_statement_imports",
        type_="check",
    )
    op.drop_column("bank_statement_imports", "source_size_bytes")
    op.drop_column("bank_statement_imports", "source_content")
