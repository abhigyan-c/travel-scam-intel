from unittest.mock import AsyncMock, Mock

import pytest

from app.discovery import SearchResponse, SearchUsage, discover, generate_queries
from app.integrations import public_feeds as feeds
from app.models.source import SourceType
from app.research_progress import Cursor, Progress, SavedSearch


def atom(*entries):
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        + "".join(
            f'<entry><title>{title}</title><link href="{url}"/></entry>' for title, url in entries
        )
        + "</feed>"
    ).encode()


def adapter(delegate=None, *, advisory=True, news=True):
    return feeds.PublicFeeds(delegate, "Portugal", "Lisbon", advisory=advisory, news=news)


async def test_public_search_replaces_slots_and_replay_does_not_spend(monkeypatch):
    delegate = AsyncMock()
    delegate.search.return_value = SearchResponse(usage=SearchUsage())
    read = Mock(
        return_value=atom(
            ("Portugal travel advice", "https://www.gov.uk/foreign-travel-advice/portugal"),
            ("Lisbon ticket fraud", "https://www.gov.uk/government/news/fraud-warning"),
            ("Lisbon restaurants", "https://www.gov.uk/government/news/food"),
            ("Porto scams", "https://www.gov.uk/government/news/porto"),
            ("Lisbon scams", "https://www.gov.uk.example.org/government/news/fake"),
        )
    )
    monkeypatch.setattr(feeds, "_read", read)
    search = adapter(delegate)
    plan = search.plan(generate_queries("Lisbon, Portugal"))
    cursor = Cursor(
        caps=dict(queries=6, documents=3, fetches=5, llm_calls=7), seconds_cap=30, plan=plan
    )
    for requests in (6, 0):
        progress = Progress(cursor, AsyncMock())
        result = await discover(
            "Lisbon, Portugal", SavedSearch(search, progress), query_plan=plan, max_queries=6
        )
        assert sum(u.requests for u in result.usage) == requests
        assert {r.url: r.source_type for r in result.results} == {
            feeds.ORIGIN
            + "/foreign-travel-advice/portugal/safety-and-security": SourceType.OFFICIAL_ADVISORY,
            "https://www.gov.uk/government/news/fraud-warning": SourceType.NEWS,
        }
        assert all(not r.snippet for r in result.results)
        cursor = Cursor.model_validate_json(cursor.model_dump_json())
    assert cursor.used == {"queries": 6}
    assert delegate.search.await_count == 4 and read.call_count == 2


@pytest.mark.parametrize(
    "raw",
    [
        b"<!DOCTYPE feed><feed/>",
        b"bad",
        b"a" * (feeds.LIMIT + 1),
        b"<feed/>",
        atom(("Wrong country", "https://www.gov.uk/foreign-travel-advice/spain")),
    ],
    ids=["doctype", "malformed", "oversize", "namespace", "country"],
)
async def test_invalid_advisory_is_partial_without_paid_retry(monkeypatch, raw):
    delegate = AsyncMock()
    monkeypatch.setattr(feeds, "_read", lambda path: raw)
    response = await adapter(delegate).search("govuk:advisory")
    assert response.usage.error == "feed_unavailable"
    assert not response.results
    delegate.search.assert_not_awaited()


async def test_disabled_feeds_cannot_leak_saved_markers_to_search():
    delegate = AsyncMock()
    provider = adapter(delegate, advisory=False, news=False)
    plan = generate_queries("Lisbon")
    assert provider.plan(plan) == plan
    for query in ("govuk:advisory", "govuk:news"):
        response = await provider.search(query)
        assert response.usage.requests == 0
        assert response.usage.error == "feed_disabled"
    delegate.search.assert_not_awaited()
