from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import BaseModel, SecretStr

from app.core.config import Settings
from app.core.provider_budget import ProviderBudget, ProviderBudgetError
from app.integrations.budgeted_sarvam import BudgetedSarvam
from app.integrations.serper import Serper


class Answer(BaseModel):
    answer: str


@pytest.mark.parametrize("code", ["provider_budget_exhausted", "provider_budget_unavailable"])
async def test_denial_never_calls_paid_provider(monkeypatch, code):
    search, completion = Mock(), Mock()
    monkeypatch.setattr("app.integrations.serper._search", search)
    monkeypatch.setattr("app.integrations.sarvam._request", completion)
    budget = SimpleNamespace(reserve=AsyncMock(side_effect=ProviderBudgetError(code)))
    response = await Serper(SecretStr("synthetic"), budget=budget).search("query")
    assert response.usage.error == code and response.usage.requests == 0
    result = await BudgetedSarvam(SecretStr("synthetic"), budget=budget).complete(
        system="classify", user="synthetic", schema=Answer
    )
    assert result.error == code and result.requests == 0
    search.assert_not_called()
    completion.assert_not_called()


async def test_failed_requests_keep_reservations(monkeypatch):
    budget = SimpleNamespace(reserve=AsyncMock())
    monkeypatch.setattr("app.integrations.serper._search", Mock(return_value=(503, None)))
    result = await Serper(SecretStr("synthetic"), budget=budget).search("query")
    assert result.usage.requests == 1
    budget.reserve.assert_awaited_once_with("serper")


async def test_store_failure_is_closed_even_when_ingress_disabled():
    settings = Settings(_env_file=None, environment="production", operations={"enabled": False})
    budget = ProviderBudget(settings, Mock(side_effect=OSError("sensitive details")))
    with pytest.raises(ProviderBudgetError, match="^provider_budget_unavailable$"):
        await budget.reserve("sarvam")


async def test_local_is_not_paid_production_accounting():
    sessions = Mock(side_effect=AssertionError("must not open database"))
    await ProviderBudget(Settings(_env_file=None), sessions).reserve("serper")
    sessions.assert_not_called()
