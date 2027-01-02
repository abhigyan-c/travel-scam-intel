"""Bounded GOV.UK Atom discovery. Feed entries never become evidence directly."""

import asyncio
import http.client
import re
from urllib.parse import urlencode
from xml.etree import ElementTree

from app.discovery import SearchResponse, SearchResult, SearchUsage
from app.models.source import SourceType
from app.research_priority import evidence_priority

ORIGIN = "https://www.gov.uk"
LIMIT = 512_000
ATOM = "{http://www.w3.org/2005/Atom}"


def _read(path):
    # Fixed origin, no redirects, credentials, retries or response decompression.
    connection = http.client.HTTPSConnection("www.gov.uk", timeout=5)
    try:
        connection.request(
            "GET",
            path,
            headers={"Accept": "application/atom+xml", "User-Agent": "TravelScamIntel/0.1"},
        )
        response = connection.getresponse()
        if response.status != 200 or response.headers.get_content_type() not in {
            "application/atom+xml",
            "application/xml",
            "text/xml",
        }:
            raise ValueError("feed_unavailable")
        return response.read(LIMIT + 1)
    finally:
        connection.close()


def links(raw, query, place, advisory_path=None):
    # Only UTF-8 Atom. Disallow DTDs, entity declarations and alternate encodings.
    if len(raw) > LIMIT or b"\x00" in raw or re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", raw, re.I):
        raise ValueError("invalid_feed")
    root = ElementTree.fromstring(raw.decode("utf-8-sig"))
    if root.tag != ATOM + "feed":
        raise ValueError("invalid_feed")
    found = {}
    for entry in root.findall(ATOM + "entry")[:50]:
        title = (entry.findtext(ATOM + "title") or "").strip()[:500]
        for link in entry.findall(ATOM + "link"):
            if link.get("rel", "alternate") != "alternate":
                continue
            url = link.get("href", "")
            if advisory_path:
                if url != ORIGIN + advisory_path:
                    continue
                url += "/safety-and-security"
                kind = SourceType.OFFICIAL_ADVISORY
            else:
                if not re.fullmatch(r"https://www[.]gov[.]uk/government/news/[a-z0-9-]+", url):
                    continue
                summary = (entry.findtext(ATOM + "summary") or "")[:500]
                if evidence_priority(place, title + " " + summary) == 2:
                    continue
                kind = SourceType.NEWS
            if url not in found:
                found[url] = SearchResult(
                    url=url, title=title, position=len(found) + 1, query=query, source_type=kind
                )
            if len(found) == 10:
                return list(found.values())
    return list(found.values())


class PublicFeeds:
    """Route only preselected discovery slots behind SavedSearch reservations."""

    def __init__(self, delegate, country, place, *, advisory, news):
        self.delegate = delegate
        self.place = place
        slug = country.casefold().replace(" ", "-")
        self.advisory_path = (
            "/foreign-travel-advice/" + slug
            if advisory and re.fullmatch("[a-z]+(-[a-z]+)*", slug)
            else None
        )
        self.news = news and bool(re.fullmatch("[A-Za-z][A-Za-z '-]{1,79}", place))

    def plan(self, queries):
        result = list(queries)
        if self.advisory_path:
            result[2] = "govuk:advisory"
        if self.news:
            result[4] = "govuk:news"
        return result

    async def search(self, query):
        if query not in {"govuk:advisory", "govuk:news"}:
            return await self.delegate.search(query)
        advisory = query == "govuk:advisory"
        if (advisory and not self.advisory_path) or (not advisory and not self.news):
            return SearchResponse(usage=SearchUsage(requests=0, error="feed_disabled"))
        path = (
            self.advisory_path + ".atom"
            if advisory
            else "/search/news-and-communications.atom?"
            + urlencode({"keywords": self.place + " scams"})
        )
        try:
            async with asyncio.timeout(6):
                raw = await asyncio.to_thread(_read, path)
            results = links(raw, query, self.place, self.advisory_path if advisory else None)
        except (OSError, http.client.HTTPException, ValueError, ElementTree.ParseError):
            return SearchResponse(usage=SearchUsage(error="feed_unavailable"))
        if advisory and not results:
            return SearchResponse(usage=SearchUsage(error="feed_unavailable"))
        return SearchResponse(results=results, usage=SearchUsage(returned_results=len(results)))
