from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.extraction import extract_passage
from app.integrations.sarvam import Completion
from app.relevance import Passage
from app.web_extraction import WebExtraction


def passage(start, text):
    return Passage(index=int(start > 0), start=start, end=start + len(text), text=text)


FIRST = passage(0, "In Lisbon, a taxi driver demanded an extra fare.")
SECOND = passage(55, "At Grand Palace, a stranger falsely claimed it was closed.")


def claim(source, place):
    return dict(
        claim=source.text,
        evidence_quote=source.text,
        location=place,
        approach=[],
        methods=[],
        warning_signs=[],
        entities=[],
        occurred_at=None,
        first_hand=None,
        sensitive=False,
        confidence=0.9,
    )


async def test_batch_counts_once_and_checks_each_passage_independently():
    async def complete(*, schema, **kwargs):
        schema.model_json_schema()
        a = {"claims": [claim(FIRST, "Lisbon")]}
        b = {"claims": [claim(SECOND, "Lisbon")]}
        with pytest.raises(ValidationError):
            schema(first=b, second=a)
        return Completion(
            data=schema(first=a, second=b),
            requests=1,
            usage={"total_tokens": 777},
            request_id="pair",
        )

    delegate = AsyncMock()
    delegate.complete.side_effect = complete
    client = WebExtraction(delegate, {0: SECOND})
    client.passage = FIRST
    first = await extract_passage(FIRST, client)
    client.passage = SECOND
    second = await extract_passage(SECOND, client)
    assert first.data.claims[0].location == "Lisbon"
    assert second.error is None and second.data.claims[0].location is None
    assert second.data.claims[0].evidence_quote == SECOND.text
    assert client.discarded == {SECOND.start: ["location"]}
    assert first.requests + second.requests == 1
    assert first.usage == {"total_tokens": 777} and not second.usage
    delegate.complete.assert_awaited_once()


@pytest.mark.parametrize("error", ["pipeline_headroom", "run_llm_limit", "rate_limited"])
async def test_batch_never_retries_a_denied_request(error):
    delegate = AsyncMock()
    delegate.complete.return_value = Completion(error=error)
    client = WebExtraction(delegate, {0: SECOND})
    client.passage = FIRST
    assert (await extract_passage(FIRST, client)).error == error
    delegate.complete.assert_awaited_once()


async def test_single_fallback_after_truncated_pair_uses_same_client():
    delegate = AsyncMock()
    delegate.complete.side_effect = [
        Completion(error="incomplete", requests=1),
        Completion(error="pipeline_headroom"),
    ]
    client = WebExtraction(delegate, {0: SECOND})
    client.passage = FIRST
    assert (await extract_passage(FIRST, client)).error == "pipeline_headroom"
    assert delegate.complete.await_count == 2
    assert not client.saved


async def test_web_review_limits_optional_fields_without_loosening_the_quote():
    delegate = AsyncMock()
    delegate.complete.return_value = Completion(error="pipeline_headroom")
    client = WebExtraction(delegate, {})
    client.passage = FIRST
    await extract_passage(FIRST, client, review_empty=True)
    schema = delegate.complete.await_args.kwargs["schema"]
    valid = claim(FIRST, "Lisbon")
    assert schema(claims=[valid]).claims[0].location == "Lisbon"
    for changes in [{"methods": ["invented"]}, {"evidence_quote": SECOND.text}]:
        with pytest.raises(ValidationError):
            schema(claims=[{**valid, **changes}])


async def test_web_mechanism_survives_optional_errors_but_not_an_unsupported_identity():
    from app.extraction import ClaimBatch, ExtractedClaim

    delegate = AsyncMock()
    client = WebExtraction(delegate, {})
    client.passage = FIRST
    raw = claim(FIRST, "Lis")
    raw.update(methods=["demanded", "imaginary"], occurred_at="2020-01-01T00:00:00Z")
    for names in ([], ["Unknown Company"]):
        extracted = ExtractedClaim.model_validate({**raw, "entities": names})
        delegate.complete.return_value = Completion(data=ClaimBatch(claims=[extracted]), requests=1)
        result = await extract_passage(FIRST, client)
        if names:
            assert result.error == "invalid_grounding" and result.preserve_hold
        else:
            retained = result.data.claims[0]
            assert retained.location is None and retained.occurred_at is None
            assert retained.claim == raw["claim"] and retained.methods == ["demanded"]
            assert client.discarded[0] == ["location", "methods", "occurred_at"]


def test_occurrence_enrichment_requires_grounded_time():
    from app.extraction import ClaimBatch, ExtractedClaim
    from app.web_extraction import enrich_claims

    when = "2026-04-22T08:00:00Z"
    p = passage(0, FIRST.text + " Reported occurrence: " + when)
    raw = ExtractedClaim.model_validate({**claim(p, "Lisbon"), "occurred_at": when})
    batch, dropped = enrich_claims(ClaimBatch(claims=[raw]), p)
    assert batch.claims[0].occurred_at == when and not dropped
