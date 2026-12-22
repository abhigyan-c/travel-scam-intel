from datetime import date

from sqlalchemy import CheckConstraint, Date, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


class ProviderBudgetWindow(Base):
    __tablename__ = "provider_budget_windows"
    __table_args__ = (
        CheckConstraint("provider IN ('serper','sarvam')", name="ck_provider_budget_provider"),
        CheckConstraint("period IN ('day','month')", name="ck_provider_budget_period"),
        CheckConstraint("reserved >= 0", name="ck_provider_budget_reserved"),
    )
    provider: Mapped[str] = mapped_column(String(16), primary_key=True)
    period: Mapped[str] = mapped_column(String(8), primary_key=True)
    starts_on: Mapped[date] = mapped_column(Date, primary_key=True)
    reserved: Mapped[int] = mapped_column(Integer, nullable=False)
