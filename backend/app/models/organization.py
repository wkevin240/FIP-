from sqlalchemy import Boolean, CheckConstraint, Column, String
from sqlalchemy.orm import relationship

from app.db.base import Base


class Organization(Base):
    __tablename__ = "organizations"
    __table_args__ = (
        CheckConstraint(
            "functional_currency_code IS NULL OR functional_currency_code ~ '^[A-Z]{3}$'",
            name="ck_organizations_functional_currency_code",
        ).ddl_if(dialect="postgresql"),
    )

    name = Column(String(255), unique=True, index=True, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    functional_currency_code = Column(String(3), nullable=True)

    memberships = relationship(
        "OrganizationMembership", back_populates="organization", cascade="all, delete-orphan"
    )
    accounts = relationship("Account", back_populates="organization")
    fiscal_years = relationship("FiscalYear", back_populates="organization")
    fiscal_periods = relationship("FiscalPeriod", back_populates="organization")
