import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import Settings
from app.core.provider_budget import ProviderBudget, ProviderBudgetError
from app.db.session import create_database_engine
from app.models import ProviderBudgetWindow

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("RUN_INFRA_TESTS") != "1", reason="infrastructure"),
]


@pytest.fixture
async def store():
    engine = create_database_engine(Settings())
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    # Reserved synthetic era, independent of real provider usage.
    start = datetime(2091, 6, 10, tzinfo=UTC)
    try:
        yield sessions, start
    finally:
        async with sessions() as session, session.begin():
            await session.execute(
                delete(ProviderBudgetWindow).where(
                    ProviderBudgetWindow.starts_on >= start.date().replace(day=1),
                    ProviderBudgetWindow.starts_on
                    < start.date().replace(year=2092, month=1, day=1),
                )
            )
        await engine.dispose()


async def test_atomic_limits_shared_across_instances_and_rollover(store):
    sessions, start = store
    clock = [start]
    config = Settings(
        _env_file=None,
        environment="production",
        provider_limits={
            "serper_per_day": 3,
            "serper_per_month": 4,
        },
    )
    clients = [ProviderBudget(config, sessions, clock=lambda: clock[0]) for _ in range(2)]

    async def attempt(i):
        try:
            await clients[i % 2].reserve("serper")
            return True
        except ProviderBudgetError as exc:
            assert exc.code == "provider_budget_exhausted"
            return False

    assert sum(await asyncio.gather(*(attempt(i) for i in range(12)))) == 3
    clock[0] += timedelta(days=1)
    assert await attempt(0)
    assert not await attempt(1)
    # A monthly rejection must roll back the corresponding daily reservation.
    async with sessions() as session:
        row = await session.get(ProviderBudgetWindow, ("serper", "day", clock[0].date()))
        assert row.reserved == 1
    restarted = ProviderBudget(config, sessions, clock=lambda: clock[0])
    with pytest.raises(ProviderBudgetError):
        await restarted.reserve("serper")
    clock[0] = start.replace(month=7)
    await restarted.reserve("serper")


async def test_zero_limit_and_provider_isolation(store):
    sessions, start = store
    config = Settings(
        _env_file=None, environment="production", provider_limits={"serper_per_day": 0}
    )
    budget = ProviderBudget(config, sessions, clock=lambda: start)
    with pytest.raises(ProviderBudgetError, match="provider_budget_exhausted"):
        await budget.reserve("serper")
    await budget.reserve("sarvam")
    async with sessions() as session:
        rows = (
            await session.scalars(
                select(ProviderBudgetWindow).where(
                    ProviderBudgetWindow.starts_on >= start.date().replace(day=1)
                )
            )
        ).all()
        assert len(rows) == 2
        assert {row.provider for row in rows} == {"sarvam"}
