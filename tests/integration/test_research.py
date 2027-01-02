import asyncio
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.core.config import Settings
from app.discovery import SearchResponse, SearchResult, SearchUsage
from app.extraction import ClaimBatch, ExtractedClaim
from app.integrations.fetch import FetchedPage, FetchError
from app.integrations.sarvam import Completion
from app.integrations.storage import create_storage_client, ensure_bucket
from app.models import Claim, Document, Source
from app.relevance import Relevance
from app.research import ResearchLimits, research_location

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("RUN_INFRA_TESTS") != "1", reason="set RUN_INFRA_TESTS=1"),
]
CASE = json.loads((Path(__file__).parents[1] / "fixtures/extraction_cases.json").read_text())[0]


@pytest.fixture
def boundaries():
    settings = Settings()
    storage = create_storage_client(settings)
    ensure_bucket(storage, settings.s3_bucket)
    keys = set()
    url = f"https://example.org/research/{uuid4()}"
    provider, fetcher, llm = AsyncMock(), AsyncMock(), AsyncMock()
    provider.search.return_value = SearchResponse(
        results=[
            SearchResult(url=url, title="Fixture report", position=1, query="Bangkok tourist scams")
        ],
        usage=SearchUsage(returned_results=1, reported_credits=1),
    )

    async def fetch(requested):
        raw = CASE["text"].encode()
        keys.add(
            f"raw/{hashlib.sha256(requested.encode()).hexdigest()}/{hashlib.sha256(raw).hexdigest()}"
        )
        return FetchedPage(requested, raw, "text/plain")

    fetcher.fetch.side_effect = fetch

    async def complete(**kwargs):
        data = (
            Relevance(relevant=True, category="fare", confidence=0.9, reason="Reported fare demand")
            if kwargs["schema"] is Relevance
            else ClaimBatch(claims=[ExtractedClaim.model_validate(CASE["claim"])])
        )
        return Completion(data=data, requests=1, usage={"total_tokens": 100})

    llm.complete.side_effect = complete
    yield (
        {
            "provider": provider,
            "fetcher": fetcher,
            "llm": llm,
            "storage": storage,
            "bucket": settings.s3_bucket,
        },
        url,
    )
    try:
        for key in keys:
            storage.delete_object(Bucket=settings.s3_bucket, Key=key)
    finally:
        storage.close()


def limits(**changes):
    return ResearchLimits(queries=1, **changes)


async def test_location_alone_produces_traceable_claim_and_retry_reuses_llm_outputs(
    session, boundaries
):
    deps, url = boundaries
    result = await research_location(session, "Bangkok", **deps, limits=limits())
    assert result.status == "ok" and result.complete and len(result.claim_ids) == 1
    stored = await session.scalar(
        select(Claim)
        .where(Claim.id == UUID(result.claim_ids[0]))
        .options(joinedload(Claim.document).joinedload(Document.source))
    )
    assert stored.document.source.canonical_url == url
    assert stored.document.source.platform == "example.org"
    assert str(stored.location_id) == result.location_id
    assert stored.structured_data["publication_status"] == "held"
    lineage = stored.structured_data["extraction"]
    assert (
        stored.document.clean_text[lineage["quote_start"] : lineage["quote_end"]]
        == CASE["claim"]["evidence_quote"]
    )
    repeated = await research_location(session, "Bangkok", **deps, limits=limits())
    assert repeated.claim_ids == result.claim_ids and repeated.usage["llm_calls"] == 0
    assert deps["llm"].complete.await_count == 2
    assert result.usage["search"][0]["requests"] == 1


async def test_fetch_failure_does_not_discard_later_success(session, boundaries):
    deps, url = boundaries
    failed = f"https://example.org/failure/{uuid4()}"
    deps["provider"].search.return_value.results.insert(
        0, SearchResult(url=failed, position=1, query="q")
    )
    original = deps["fetcher"].fetch.side_effect

    async def fetch(requested):
        if requested == failed:
            raise FetchError("http_status")
        return await original(requested)

    deps["fetcher"].fetch.side_effect = fetch
    result = await research_location(session, "Bangkok", **deps, limits=limits())
    assert result.status == "partial" and len(result.claim_ids) == 1
    assert result.fetched == 2 and result.errors[0]["stage"] == "ingestion"
    assert await session.scalar(select(Source.id).where(Source.canonical_url == failed)) is None


@pytest.mark.parametrize("error,status", [(None, "empty"), ("rate_limited", "failed")])
async def test_successful_empty_is_distinct_from_provider_failure(
    session, boundaries, error, status
):
    deps, _ = boundaries
    deps["provider"].search.return_value = SearchResponse(usage=SearchUsage(error=error))
    result = await research_location(session, "Fiji", **deps, limits=limits())
    assert result.status == status and result.claim_ids == []
    assert (result.message == "Nothing was found.") == (error is None)
    deps["fetcher"].fetch.assert_not_called()
    deps["llm"].complete.assert_not_called()


async def test_fetch_and_model_call_limits_are_enforced(session, boundaries):
    deps, url = boundaries
    deps["provider"].search.return_value.results.append(
        SearchResult(url=url + "/second", position=2, query="q")
    )
    result = await research_location(
        session, "Bangkok", **deps, limits=limits(fetches=1, llm_calls=1)
    )
    assert result.status == "partial" and result.fetched == 1
    assert result.claim_ids == [] and result.usage["llm_calls"] == 1
    deps["fetcher"].fetch.assert_awaited_once()
    deps["llm"].complete.assert_awaited_once()


async def test_deadline_retains_previous_claims(session, boundaries):
    deps, url = boundaries
    slow = url + "/slow"
    deps["provider"].search.return_value.results.append(
        SearchResult(url=slow, position=2, query="q")
    )
    original = deps["fetcher"].fetch.side_effect

    async def fetch(requested):
        if requested == slow:
            await asyncio.sleep(5)
        return await original(requested)

    deps["fetcher"].fetch.side_effect = fetch
    result = await research_location(session, "Bangkok", **deps, limits=limits(timeout=1))
    assert result.status == "partial" and len(result.claim_ids) == 1
    assert any(error["code"] == "deadline" for error in result.errors)


async def test_model_failure_is_incomplete_not_negative(session, boundaries):
    deps, _ = boundaries
    deps["llm"].complete.side_effect = None
    deps["llm"].complete.return_value = Completion(error="rate_limited", requests=1)
    result = await research_location(session, "Bangkok", **deps, limits=limits())
    assert result.status == "partial" and result.claim_ids == []
    assert len(result.documents) == 1 and not result.documents[0]["relevance_complete"]
    assert result.usage["llm"][0]["error"] == "rate_limited"


async def test_long_article_reserves_budget_for_extraction(session, boundaries, monkeypatch):
    deps, _ = boundaries
    monkeypatch.setitem(CASE, "text", CASE["text"] + " Additional source account. " * 400)
    result = await research_location(session, "Bangkok", **deps, limits=limits(llm_calls=2))
    assert result.status == "partial" and len(result.claim_ids) == 1
    assert result.usage["llm_calls"] == 2 and result.documents[0]["relevance_passages"] == 1


async def test_slow_classification_leaves_time_for_grounded_extraction(
    session, boundaries, monkeypatch
):
    deps, _ = boundaries
    monkeypatch.setitem(CASE, "text", CASE["text"] + " Additional source account. " * 400)
    original = deps["llm"].complete.side_effect

    async def complete(**kwargs):
        if kwargs["schema"] is Relevance:
            await asyncio.sleep(0.4)
        return await original(**kwargs)

    deps["llm"].complete.side_effect = complete
    result = await research_location(session, "Bangkok", **deps, limits=limits(timeout=2))
    assert result.status == "partial" and len(result.claim_ids) == 1
    assert not result.documents[0]["relevance_complete"]
    assert any(row["stage"] == "extraction" for row in result.diagnostics["stage_timings"])
    document = await session.get(Document, UUID(result.documents[0]["document_id"]))
    assert document.document_metadata["relevance"]["assessments"]


async def test_host_access_denial_defers_other_pages_but_keeps_useful_other_host(
    session, boundaries
):
    deps, url = boundaries
    blocked = "https://denied.example/first"
    later = "https://denied.example/second"
    deferred = "https://denied.example/third"
    deps["provider"].search.return_value.results = [
        SearchResult(url=blocked, position=1, query="q"),
        SearchResult(url=later, position=2, query="q"),
        SearchResult(url=deferred, position=3, query="q"),
        SearchResult(url=url, position=3, query="q"),
    ]
    original = deps["fetcher"].fetch.side_effect

    async def fetch(requested):
        if requested.startswith("https://denied.example/"):
            raise FetchError("http_status", status=403)
        return await original(requested)

    deps["fetcher"].fetch.side_effect = fetch
    result = await research_location(session, "Bangkok", **deps, limits=limits())
    assert len(result.claim_ids) == 1 and result.status == "partial" and result.fetched == 3
    assert result.diagnostics["acquisition"]["deferred"] == {"repeated_access_denied": 1}
    assert await session.scalar(select(Source.id).where(Source.canonical_url == deferred)) is None


async def test_fetch_timeout_leaves_budget_for_a_different_source(session, boundaries):
    deps, url = boundaries
    slow = "https://slow.example/first"
    deps["provider"].search.return_value.results.insert(
        0, SearchResult(url=slow, position=1, query="q")
    )
    original = deps["fetcher"].fetch.side_effect

    async def fetch(requested):
        if requested == slow:
            await asyncio.sleep(5)
        return await original(requested)

    deps["fetcher"].fetch.side_effect = fetch
    result = await research_location(
        session, "Bangkok", **deps, limits=limits(timeout=2, fetch_timeout=0.05)
    )
    assert len(result.claim_ids) == 1 and result.fetched == 2
    assert any(e["code"] == "acquisition_timeout" for e in result.errors)


async def test_slow_object_storage_does_not_consume_the_origin_fetch_cap(
    session, boundaries, monkeypatch
):
    import time

    from app.db import ingestion

    deps, _ = boundaries
    store = ingestion._store_raw

    def slow_store(*args):
        time.sleep(0.05)
        return store(*args)

    monkeypatch.setattr(ingestion, "_store_raw", slow_store)
    result = await research_location(
        session, "Bangkok", **deps, limits=limits(timeout=2, fetch_timeout=0.01)
    )
    assert result.complete and len(result.claim_ids) == 1


async def test_only_unsupported_discovery_results_are_not_successful_empty(session, boundaries):
    deps, _ = boundaries
    deps["provider"].search.return_value.results = [
        SearchResult(url="https://example.org/report.pdf", position=1, query="q")
    ]
    result = await research_location(session, "Bangkok", **deps, limits=limits())
    assert not result.complete and result.message != "Nothing was found."
    deps["fetcher"].fetch.assert_not_called()
    deps["llm"].complete.assert_not_called()


async def test_cooling_host_replaced_before_fetch_budget_is_spent(session, boundaries):
    from app.db.acquisition import cooling_hosts, record

    deps, url = boundaries
    host = "denied.example.org"
    await record(session, host, "denied")
    assert not await cooling_hosts(session, {host})
    await record(session, host, "denied")
    assert await cooling_hosts(session, {host}) == {host}
    response = deps["provider"].search.return_value
    response.results.insert(
        0,
        SearchResult(
            url=f"https://{host}/scams", title="Bangkok taxi scams", position=1, query="q"
        ),
    )
    await research_location(session, "Bangkok", **deps, limits=limits(fetches=1))
    deps["fetcher"].fetch.assert_awaited_once_with(url)
    await record(session, host, "ready")
    assert not await cooling_hosts(session, {host})


async def test_historical_fallback_never_refreshes_or_refunds(session, boundaries):
    from app.research_progress import Cursor, Progress, candidate_key

    deps, url = boundaries
    original = await research_location(session, "Bangkok", **deps, limits=limits())
    assert original.claim_ids
    deps["fetcher"].fetch.side_effect = FetchError("http_status", status=403)
    for attempts in (1, 1, 0):
        cursor = Cursor(
            caps=dict(queries=1, fetches=1, documents=1, llm_calls=4),
            seconds_cap=30,
        )
        result = await research_location(
            session,
            "Bangkok",
            **deps,
            limits=limits(),
            progress=Progress(cursor, AsyncMock()),
            checkpoint=AsyncMock(),
        )
        assert result.claim_ids == original.claim_ids
        assert not result.complete
        assert result.documents[0]["historical_at"]
        item = cursor.candidates[candidate_key(url)]
        assert "fetched_at" not in item
        assert cursor.used.get("fetches", 0) == attempts
        assert cursor.used["documents"] == 1 and cursor.used["queries"] == 1
    assert deps["fetcher"].fetch.await_count == 3


async def test_throttle_expires_and_older_denials_do_not_extend_streak(session):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from app.db.acquisition import cooling_hosts, record
    from app.models.source import AcquisitionHost

    host = "cooldown.example.org"
    assert await record(session, host, "rate_limited")
    assert await cooling_hosts(session, {host}) == {host}
    past = datetime.now(UTC) - timedelta(days=2)
    await session.execute(
        update(AcquisitionHost)
        .where(AcquisitionHost.host == host)
        .values(retry_after=past, last_attempt=past, streak=1)
    )
    assert not await cooling_hosts(session, {host})
    assert not await record(session, host, "denied")
    assert await record(session, host, "empty")


async def test_advisory_feed_consumes_a_slot_and_fetches_the_article(
    session, boundaries, monkeypatch
):
    from app.integrations import public_feeds
    from app.research_progress import Cursor, Progress

    deps, _ = boundaries
    delegate = deps["provider"]
    delegate.search.return_value = SearchResponse(usage=SearchUsage())
    deps["provider"] = public_feeds.PublicFeeds(
        delegate, "Thailand", "Bangkok", advisory=True, news=False
    )
    base = "https://www.gov.uk/foreign-travel-advice/thailand"
    raw = (
        f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Thailand travel advice</title>'
        f'<link href="{base}"/></entry></feed>'
    ).encode()
    monkeypatch.setattr(public_feeds, "_read", lambda path: raw)
    cursor = Cursor(caps=dict(queries=6, documents=2, fetches=2, llm_calls=6), seconds_cap=30)
    result = await research_location(
        session,
        "Bangkok, Thailand",
        **deps,
        limits=ResearchLimits(queries=6),
        progress=Progress(cursor, AsyncMock()),
        checkpoint=AsyncMock(),
    )
    assert delegate.search.await_count == 5
    assert cursor.used["queries"] == 6 and cursor.used["fetches"] == 1
    deps["fetcher"].fetch.assert_awaited_once_with(base + "/safety-and-security")
    assert result.claim_ids
