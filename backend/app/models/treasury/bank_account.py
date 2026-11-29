from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)

from app.db.base import Base


class TreasuryBankAccount(Base):
    """Tenant-scoped bank profile mapped to one ledger account."""

    __tablename__ = "treasury_bank_accounts"
    __table_args__ = (
        UniqueConstraint("organization_id", "id", name="uq_treasury_bank_accounts_org_id"),
        UniqueConstraint(
            "organization_id",
            "ledger_account_id",
            name="uq_treasury_bank_accounts_org_ledger",
        ),
        ForeignKeyConstraint(
            ["organization_id", "ledger_account_id"],
            ["accounts.organization_id", "accounts.id"],
            name="fk_treasury_bank_accounts_org_ledger",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "btrim(account_name) <> ''",
            name="ck_treasury_bank_accounts_name_not_blank",
        ).ddl_if(dialect="postgresql"),
        CheckConstraint(
            "currency_code ~ '^[A-Z]{3}$'",
            name="ck_treasury_bank_accounts_currency_canonical",
        ).ddl_if(dialect="postgresql"),
        Index("ix_treasury_bank_accounts_org_active", "organization_id", "is_active"),
    )

    organization_id = Column(
        String,
        ForeignKey("organizations.id", ondelete="RESTRICT"),
        nullable=False,
    )
    ledger_account_id = Column(String, nullable=False)
    bank_name = Column(String(128), nullable=True)
    account_name = Column(String(255), nullable=False)
    currency_code = Column(String(3), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_by = Column(
        String,
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
