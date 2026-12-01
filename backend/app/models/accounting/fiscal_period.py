from sqlalchemy import BigInteger, CheckConstraint, Column, Date, Enum as SQLEnum, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import relationship
from app.db.base import Base
from app.core.enums.accounting import FiscalPeriodStatus

class FiscalPeriod(Base):
    __tablename__ = "fiscal_periods"
    __table_args__ = (
        UniqueConstraint("organization_id", "fiscal_year_id", "name", name="uq_fiscal_period_organization_year_name"),
        CheckConstraint("end_date > start_date", name="ck_fiscal_period_dates"),
        CheckConstraint("source_revision >= 0", name="ck_fiscal_periods_source_revision_nonnegative"),
    )
    
    name = Column(String(100), nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    status = Column(SQLEnum(FiscalPeriodStatus), default=FiscalPeriodStatus.OPEN, nullable=False)
    source_revision = Column(BigInteger, nullable=False, default=0, server_default="0")
    fiscal_year_id = Column(String, ForeignKey("fiscal_years.id"), nullable=False)
    organization_id = Column(String, ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False, index=True)

    fiscal_year = relationship("FiscalYear", back_populates="periods")
    organization = relationship("Organization", back_populates="fiscal_periods")
