from sqlalchemy import (
    CheckConstraint,
    Column,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.db.base import Base


class CustomerReceipt(Base):
    """Immutable customer receipt source document; allocation state is derived."""

    __tablename__ = "customer_receipts"
    __table_args__ = (
        UniqueConstraint("organization_id", "receipt_number", name="uq_customer_receipts_organization_number"),
        UniqueConstraint("organization_id", "id", name="uq_customer_receipts_organization_id_id"),
        UniqueConstraint(
            "organization_id",
            "id",
            "customer_id",
            name="uq_customer_receipts_org_customer_id",
        ),
        ForeignKeyConstraint(
            ["organization_id", "customer_id"],
            ["customers.organization_id", "customers.id"],
            name="fk_customer_receipts_organization_customer",
            ondelete="RESTRICT",
        ),
        CheckConstraint("btrim(receipt_number) <> ''", name="ck_customer_receipts_number_not_blank").ddl_if(
            dialect="postgresql"
        ),
        CheckConstraint("currency_code ~ '^[A-Z]{3}$'", name="ck_customer_receipts_currency_canonical").ddl_if(
            dialect="postgresql"
        ),
        CheckConstraint("amount > 0", name="ck_customer_receipts_amount_positive"),
        Index("ix_customer_receipts_org_customer_date", "organization_id", "customer_id", "receipt_date"),
        Index(
            "ix_customer_receipts_org_currency_date_amount",
            "organization_id",
            "currency_code",
            "receipt_date",
            "amount",
        ),
    )

    organization_id = Column(String, ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False)
    customer_id = Column(String, nullable=False)
    receipt_number = Column(String(100), nullable=False)
    receipt_date = Column(Date, nullable=False)
    currency_code = Column(String(3), nullable=False)
    amount = Column(Numeric(20, 2), nullable=False)
    created_by = Column(String, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)

    organization = relationship("Organization")
    customer = relationship("Customer", overlaps="organization")
    creator = relationship("User", foreign_keys=[created_by])
