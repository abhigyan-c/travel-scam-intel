"""Durable, atomic pre-call quotas; no prompt text, credentials or user identifiers."""

import asyncio
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert


class ProviderPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    serper_per_day: int = Field(default=100, ge=0, le=100000)
    serper_per_month: int = Field(default=2000, ge=0, le=1000000)
    sarvam_per_day: int = Field(default=1000, ge=0, le=100000)
    sarvam_per_month: int = Field(default=20000, ge=0, le=1000000)


class ProviderBudgetError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class ProviderBudget:
    def __init__(self, settings, sessions, *, clock=lambda: datetime.now(UTC)):
        self.policy = settings.provider_limits
        self.sessions = sessions
        self.clock = clock
        # Independent of the HTTP admission switch: disabling ingress quotas must
        # not silently remove paid-provider protection.
        self.enabled = settings.environment == "production"

    async def reserve(self, provider):
        from app.models.provider_budget import ProviderBudgetWindow

        if provider not in {"serper", "sarvam"}:
            raise ValueError("invalid_provider")
        if not self.enabled:
            return
        now = self.clock().astimezone(UTC).date()
        windows = [("day", now), ("month", now.replace(day=1))]
        try:
            async with asyncio.timeout(3):
                async with self.sessions() as session, session.begin():
                    for period, start in windows:
                        limit = getattr(self.policy, f"{provider}_per_{period}")
                        if limit == 0:
                            raise ProviderBudgetError("provider_budget_exhausted")
                        statement = insert(ProviderBudgetWindow).values(
                            provider=provider, period=period, starts_on=start, reserved=1
                        )
                        statement = statement.on_conflict_do_update(
                            index_elements=["provider", "period", "starts_on"],
                            set_={"reserved": ProviderBudgetWindow.reserved + 1},
                            where=ProviderBudgetWindow.reserved < limit,
                        ).returning(ProviderBudgetWindow.reserved)
                        if await session.scalar(statement) is None:
                            # Roll back BOTH windows if either is exhausted.
                            raise ProviderBudgetError("provider_budget_exhausted")
        except ProviderBudgetError:
            raise
        except Exception:
            raise ProviderBudgetError("provider_budget_unavailable") from None
