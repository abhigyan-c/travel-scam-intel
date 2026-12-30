"""Batch independent first attempts only. Reviews always run on one passage."""

import json

from pydantic import ConfigDict, create_model

from app.extraction import SYSTEM_PROMPT, source_bound_schema
from app.integrations.sarvam import Completion

WEB_POLICY = "paired-v2"

GUIDANCE = """
Describe the specific mechanism in claim, using only the retained quote. For optional
approach, methods and warning_signs, prefer [] over a paraphrase. Only literal contiguous
substrings of evidence_quote are allowed. No punctuation or case changes.
Choose a quote containing both the deceptive act and its explicit place when available.
Copy the most specific stated place into location. A generic phrase like "the hall"
is not a geographic name. Never infer geography from a nearby unrelated sentence.
A geographic name, airport or landmark used only as a setting does not identify an
accused party. A generic anonymous fare dispute alone is not sensitive. Keep sensitive
true for identifiable accusations, personal details and other sensitive allegations.
Retain every named implicated person or business in entities.
For EACH result check entities last: "driver", "taxi driver", "seller", "stranger",
"someone", "man" and "woman" are roles. Never put these in entities.
For an anonymous taxi overcharge or meter trick with no private details, named accused
or other sensitive facts, output "entities": [], "sensitive": false. Deception and
overcharging alone are not sensitive. Each passage has its own sensitivity decision.
If an actual implicated business or person is named, copy its exact name and hold.
"""
PAIR = """
Return first and second as separate results, each obeying the same extraction rules.
Use only the corresponding passage for each result, including location and identity.
Never transfer facts between passages. Keep summaries short. Omit optional lists of
methods, approaches and warning signs if needed. Return empty claims for unsupported acts.
"""


class WebExtraction:
    def __init__(self, client, pairs):
        self.client = client
        self.pairs = pairs
        self.saved = {}
        self.passage = None

    async def complete(self, *, system, user, schema):
        if system != SYSTEM_PROMPT:
            # A correction is always a fresh selection from the original passage.
            return await self.client.complete(
                system=system + GUIDANCE + "\nFor this review use [] for approach, methods and "
                "warning_signs. Retain the mechanism in claim and the exact source quote.",
                user=user,
                schema=source_bound_schema(self.passage, core_only=True),
            )
        start = self.passage.start
        if start in self.saved:
            return self.saved.pop(start)
        second = self.pairs.get(start)
        if second is not None:
            payload = json.dumps(
                {"first": self.passage.text, "second": second.text}, ensure_ascii=False
            )
            if len(payload) <= 32000:
                paired = create_model(
                    "PairedWebClaims",
                    __config__=ConfigDict(extra="forbid", strict=True),
                    first=(schema, ...),
                    second=(source_bound_schema(second), ...),
                )
                result = await self.client.complete(
                    system=system + GUIDANCE + PAIR, user=payload, schema=paired
                )
                if result.data is not None:
                    # The first record accounts for the entire request, including tokens.
                    self.saved[second.start] = Completion(
                        data=result.data.second, request_id=result.request_id, requests=0
                    )
                    return Completion(data=result.data.first, **result.model_dump(exclude={"data"}))
                if result.error not in {"invalid_response", "incomplete"}:
                    return result
                # A size/schema failure falls back through the same budgeted client.
                self.pairs.clear()
        return await self.client.complete(system=system + GUIDANCE, user=user, schema=schema)
