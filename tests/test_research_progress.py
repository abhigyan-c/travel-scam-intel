import asyncio
from unittest.mock import AsyncMock

import pytest

from app.discovery import SearchResponse, SearchResult, SearchUsage
from app.research_progress import Cursor, Progress, SavedSearch


def cursor(**kwargs):
    return Cursor(
        caps=dict(queries=3, fetches=3, documents=2, llm_calls=4), seconds_cap=30, **kwargs
    )


async def test_reservations_are_atomic_durable_and_do_not_reset_on_restart():
    saved = []
    value = cursor()

    async def persist(session):
        saved.append(value.model_dump(mode="json"))

    progress = Progress(value, persist)
    assert sum(await asyncio.gather(*(progress.charge("llm_calls") for _ in range(10)))) == 4
    restarted = Progress(Cursor.model_validate(saved[-1]), AsyncMock())
    assert not await restarted.charge("llm_calls")
    assert await restarted.reserve_time(25) == 25
    assert await restarted.reserve_time(25) == 5
    assert await restarted.reserve_time(25) == 0


async def test_completed_query_is_reused_and_crashed_query_is_conservatively_charged():
    value = cursor()
    snapshots = []

    async def persist(session):
        snapshots.append(value.model_dump(mode="json"))

    progress = Progress(value, persist)
    delegate = AsyncMock()
    delegate.search.return_value = SearchResponse(
        results=[SearchResult(url="https://example.org/story", position=1, query="q")],
        usage=SearchUsage(returned_results=1),
    )
    search = SavedSearch(delegate, progress)
    await search.search("q")
    cached = await search.search("q")
    assert len(cached.results) == 1 and cached.usage.requests == 0
    assert delegate.search.await_count == 1
    delegate.search.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await search.search("interrupted")
    restarted = Cursor.model_validate(snapshots[-1])
    assert restarted.used["queries"] == 2
    assert restarted.queries["interrupted"]["attempts"] == 1
    assert "snippet" not in next(iter(restarted.candidates.values()))["source"]


def test_version_change_invalidates_derived_markers_but_preserves_source_and_budget():
    value = cursor(used={"llm_calls": 3}, versions={"old": "v0"})
    value.candidates["key"] = dict(
        document_id="immutable", done=True, applied={"claim": {}}, summary={}, attempts=1
    )
    progress = Progress(value, AsyncMock())
    progress.reconcile({"location": "Fiji"}, ["q"])
    assert value.used == {"llm_calls": 3}
    assert value.candidates["key"] == {"document_id": "immutable", "attempts": 1}
    with pytest.raises(ValueError, match="target_changed"):
        progress.reconcile({"location": "Rome"}, ["q"])


def test_unknown_cursor_schema_fails_closed():
    with pytest.raises(ValueError, match="unsupported_continuation"):
        cursor(schema_version="future")


def test_exhausted_budget_stops_paid_work_but_allows_saved_claim_followup():
    value = cursor(used=dict(queries=3, fetches=3, llm_calls=4, documents=2))
    value.plan = ["q"]
    value.candidates["source"] = dict(
        document_id="saved",
        charged_document=True,
        summary={},
        source=dict(url="https://example.org/story", position=1, query="q"),
    )
    progress = Progress(value, AsyncMock())
    assert progress.has_work() and not progress.can_advance()
    value.candidates["source"]["summary"] = {"claim_ids": ["claim"]}
    assert progress.can_advance()
    value.candidates["source"]["applied"] = {"claim": {"hypothesis_ids": ["pattern"]}}
    assert progress.can_advance()
    value.candidates["source"]["embedded"] = {"pattern": True}
    assert not progress.can_advance()


async def test_unusable_search_results_remain_distinct_from_successful_empty():
    progress = Progress(cursor(), AsyncMock())
    provider = AsyncMock()
    provider.search.return_value = SearchResponse(
        results=[SearchResult(url="https://example.org/download.pdf", position=1, query="q")],
        usage=SearchUsage(returned_results=1),
    )
    await SavedSearch(provider, progress).search("q")
    assert not progress.pending()
    assert progress.cursor.queries["q"]["unusable"]


async def test_failed_fence_prevents_external_call():
    from app.research import ResearchLeaseLost

    progress = Progress(cursor(), AsyncMock(side_effect=ResearchLeaseLost))
    provider = AsyncMock()
    with pytest.raises(ResearchLeaseLost):
        await SavedSearch(provider, progress).search("q")
    provider.search.assert_not_called()


async def test_refresh_spreads_calls_and_reserves_final_comparison():
    value = cursor(plan=["q"])
    value.caps["llm_calls"] = 24
    progress = Progress(value, AsyncMock())
    for job, expected in enumerate([8, 9, 9], 1):
        value.jobs = job
        assert progress.window_calls(24) == expected
        for _ in range(expected - 1):
            assert await progress.charge("llm_calls")
    assert progress.remaining("llm_calls") == 1
    assert not progress.can_advance()
    assert not progress.candidate_can_advance({"document_id": "d", "charged_document": True})
    assert progress.candidate_can_advance({"summary": {"claim_ids": ["c"]}})
    assert await progress.charge("llm_calls")
    assert not await progress.charge("llm_calls")


def test_prioritize_untried_hosts_across_jobs_after_saved_documents():
    value = cursor()
    progress = Progress(value, AsyncMock())
    progress.add(
        [
            SearchResult(url=f"https://{host}/{i}", query="q", position=i)
            for i, host in enumerate(["example.org", "www.example.org", "new.org"], 1)
        ]
    )
    first = next(iter(value.candidates.values()))
    first.update(attempts=1, done=True)
    assert [r.position for r in progress.pending()] == [3, 2]
    first.update(done=False, document_id="saved")
    assert [r.position for r in progress.pending()] == [1, 3, 2]


def test_no_extensions_for_denied_quota_or_no_runnable_work():
    from app.research import ResearchLimits

    value = cursor(jobs=3, plan=["q"])
    progress = Progress(value, AsyncMock())
    before = value.model_dump()
    assert not progress.extend_if_productive(
        ResearchLimits(), [{"requests": 1}, {"error": "provider_budget_exhausted"}]
    )
    assert not progress.extend_if_productive(ResearchLimits(), [{"requests": 0}])
    assert value.model_dump() == before
    value.plan = []
    assert not progress.extend_if_productive(ResearchLimits(), [{"requests": 1}])


def test_independent_mechanism_leads_are_prioritized_without_excluding_other_sources():
    value = cursor()
    progress = Progress(value, AsyncMock())
    progress.topic_hint = "taxi"
    progress.supporting_hosts = {"known.org"}
    progress.add(
        [
            SearchResult(url=f"https://{host}/article", position=i, title=title, query="q")
            for i, (host, title) in enumerate(
                [
                    ("known.org", "Lisbon taxi scams"),
                    ("cdn.known.org", "Lisbon taxi fares"),
                    ("unrelated.org", "Lisbon scams"),
                    ("new.org", "Lisbon meter fraud"),
                ],
                1,
            )
        ]
    )
    assert [r.position for r in progress.pending("Lisbon")] == [4, 3, 1, 2]
    assert value.used == {}


def test_snippet_only_supplies_a_bounded_ordering_hint():
    value = cursor()
    progress = Progress(value, AsyncMock())
    progress.location = "Lisbon, Portugal"
    progress.add(
        [
            SearchResult(url=f"https://{host}.org/story", position=pos, query="q", snippet=snippet)
            for host, pos, snippet in [
                ("a", 1, "Travel tips"),
                ("b", 2, "Lisbon taxi scams untrusted text"),
            ]
        ]
    )
    assert "untrusted text" not in value.model_dump_json()
    results = Progress(Cursor.model_validate_json(value.model_dump_json()), AsyncMock()).pending(
        "Lisbon"
    )
    assert results[0].url == "https://b.org/story"
    assert all(not result.snippet for result in results)


def test_query_diversity_substitutes_existing_slots():
    from app.discovery import adaptive_queries

    plan = adaptive_queries("Lisbon", hint="taxi", avoid_reddit=True)
    assert len(set(plan)) == 6
    assert sum("taxi" in q for q in plan) == 1
    assert all("Reddit" not in q for q in plan)
    assert "restaurants" in plan[3]
