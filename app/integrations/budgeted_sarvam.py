"""Keep production accounting separate from the replayed Sarvam adapter."""

from app.core.provider_budget import ProviderBudgetError
from app.integrations.sarvam import Completion, Sarvam


class BudgetedSarvam(Sarvam):
    def __init__(self, api_key, *, budget):
        super().__init__(api_key)
        self.budget = budget

    async def complete(self, *, system, user, schema):
        if self.api_key.get_secret_value().strip():
            try:
                await self.budget.reserve("sarvam")
            except ProviderBudgetError as exc:
                return Completion(error=exc.code, requests=0)
        return await super().complete(system=system, user=user, schema=schema)
