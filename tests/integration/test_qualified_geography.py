import hashlib
import json
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.core.config import Settings
from app.db.resolution import RESOLUTION_VERSION, normalize_name, resolve_claim, resolve_location
from app.extraction import ClaimBatch, ExtractedClaim
from app.integrations.sarvam import Completion
from app.models import Claim, Document, Location, LocationAlias, Source
from app.relevance import Relevance
from benchmarks.research import DATA, RecordedClient, load_corpus, run_case

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.getenv("RUN_INFRA_TESTS") != "1", reason="set RUN_INFRA_TESTS=1"),
]


async def place(session, name):
    return await session.scalar(
        select(Location).where(Location.canonical_name == normalize_name(name))
    )


@pytest.mark.parametrize("prefix", ["In", "At"])
async def test_source_locative_prefix_resolves_without_rewriting_claim_or_clearing_hold(
    session, prefix
):
    bangkok = await place(session, "Bangkok")
    location = f"{prefix} Bangkok"
    claim, _ = await quoted_claim(
        session, location, quote=f"{location}, a stranger falsely said the attraction was closed."
    )
    result = await resolve_claim(session, claim.id, parent_id=bangkok.id, create_provisional=True)
    assert result.location_id == bangkok.id
    assert result.text == location and result.component_text == "Bangkok"
    await session.refresh(claim)
    assert claim.structured_data["unresolved_location"] == location
    assert claim.structured_data["publication_status"] == "held"


async def test_source_prefix_does_not_fill_unknown_or_ungrounded_place_from_search_target(session):
    bangkok = await place(session, "Bangkok")
    claim, _ = await quoted_claim(session, "At the old station")
    result = await resolve_claim(session, claim.id, parent_id=bangkok.id, create_provisional=True)
    assert result.location_id is None
    await session.refresh(claim)
    claim.structured_data = {**claim.structured_data, "unresolved_location": "In Bangkok"}
    await session.flush()
    result = await resolve_claim(session, claim.id, parent_id=bangkok.id, create_provisional=True)
    assert result.location_id is None and result.reason == "ungrounded_location"


async def quoted_claim(session, location, *, held=True, quote=None):
    quote = quote or f"At {location}, a stranger falsely said the attraction was closed."
    source = Source(
        platform="fixture", canonical_url=f"https://example.org/{uuid4()}", source_type="other"
    )
    session.add(source)
    await session.flush()
    digest = hashlib.sha256(quote.encode()).hexdigest()
    document = Document(
        source_id=source.id,
        raw_object_path="raw/fixture",
        content_hash=digest,
        clean_text=quote,
        clean_text_hash=digest,
        language="en",
        processing_status="processed",
    )
    session.add(document)
    await session.flush()
    claim = Claim(
        document_id=document.id,
        claim_text="A traveler reports a false closure.",
        normalized_claim="a traveler reports a false closure.",
        claim_type="diversion",
        structured_data={
            "location": location,
            "unresolved_location": location,
            "evidence_quote": quote,
            "entities": [],
            "sensitive": held,
            "publication_status": "held" if held else "unreviewed",
            "extraction": {"clean_text_hash": digest, "quote_start": 0, "quote_end": len(quote)},
        },
    )
    session.add(claim)
    await session.flush()
    return claim, document


@pytest.mark.parametrize(
    "query",
    [
        "Grand Palace in Bangkok",
        "Grand Palace, Bangkok",
        "Near the Grand Palace in BKK",
        "Bangkok, Thailand",
    ],
)
async def test_qualified_names_reuse_known_hierarchy_and_preserve_input(session, query):
    result = await resolve_location(session, query, create_provisional=False)
    assert result.status == "resolved" and result.method == "qualified"
    assert result.text == query and not result.created
    assert result.hierarchy[0].name == "Thailand"
    assert result.hierarchy[1].name == "Bangkok"
    if "Palace" in query:
        assert result.hierarchy[-1].name == "Grand Palace"


async def test_named_quoted_landmark_is_provisional_repeatable_and_stays_held(session):
    bangkok = await place(session, "Bangkok")
    name = f"Fixture {uuid4().hex[:8]} Museum"
    text = name + " in Bangkok"
    claim, document = await quoted_claim(session, text)
    original = dict(claim.structured_data)
    result = await resolve_claim(session, claim.id, parent_id=bangkok.id, create_provisional=True)
    assert result.status == "provisional" and result.created
    assert result.version == RESOLUTION_VERSION and result.component_text == name
    row = await session.get(Location, result.location_id)
    assert row.parent_id == bangkok.id and row.type == "point_of_interest"
    assert row.country_code == "TH" and row.latitude is None and row.longitude is None
    again = await resolve_claim(session, claim.id, parent_id=bangkok.id, create_provisional=True)
    assert again.location_id == result.location_id and not again.created
    await session.refresh(claim)
    assert claim.document_id == document.id and claim.location_id == row.id
    for key in (
        "location",
        "unresolved_location",
        "evidence_quote",
        "extraction",
        "sensitive",
        "publication_status",
    ):
        assert claim.structured_data[key] == original[key]


@pytest.mark.parametrize(
    "query",
    [
        "the old station",
        "the old station in Bangkok",
        "a local market in Bangkok",
        "an unknown place in Bangkok",
        "a stranger at the palace in Bangkok",
        "Palace in Unknown City",
        "Grand Palace in Bangkok in Paris",
        "Grand Palace, Bangkok, Thailand",
    ],
)
async def test_missing_generic_or_unsupported_context_does_not_create_places(session, query):
    bangkok = await place(session, "Bangkok")
    claim, _ = await quoted_claim(session, query)
    before = await session.scalar(select(func.count()).select_from(Location))
    result = await resolve_claim(session, claim.id, parent_id=bangkok.id, create_provisional=True)
    assert result.status == "unresolved" and result.location_id is None
    assert await session.scalar(select(func.count()).select_from(Location)) == before


async def test_explicit_qualification_disambiguates_known_landmarks_but_not_parent_aliases(session):
    bangkok, nadi = await place(session, "Bangkok"), await place(session, "Nadi")
    name = f"Fixture {uuid4().hex[:8]} Palace"
    rows = []
    for parent in (bangkok, nadi):
        row = Location(
            name=name,
            canonical_name=normalize_name(name),
            type="point_of_interest",
            parent_id=parent.id,
            country_code=parent.country_code,
        )
        session.add(row)
        await session.flush()
        rows.append(row)
    assert (await resolve_location(session, name)).status == "ambiguous"
    qualified = await resolve_location(session, name + " in Bangkok")
    assert qualified.location_id == rows[0].id
    alias = f"Shared {uuid4().hex[:8]} City"
    for parent in (bangkok, nadi):
        session.add(
            LocationAlias(
                location_id=parent.id, alias=alias, normalized_alias=normalize_name(alias)
            )
        )
    await session.flush()
    result = await resolve_location(session, name + " in " + alias)
    assert result.location_id is None and result.reason == "qualified_parent_ambiguous"


@pytest.mark.parametrize("query", ["Grand Palace in Nadi", "Thailand in Bangkok"])
async def test_conflicting_or_inverted_hierarchy_is_not_reparented(session, query):
    result = await resolve_location(session, query)
    assert result.location_id is None


async def test_qualification_cannot_expand_the_callers_point_of_interest_scope(session):
    palace = await place(session, "Grand Palace")
    name = f"Fixture {uuid4().hex[:8]} Museum"
    before = await session.scalar(select(func.count()).select_from(Location))
    result = await resolve_location(session, name + " in Bangkok", parent_id=palace.id)
    assert result.location_id is None
    assert await session.scalar(select(func.count()).select_from(Location)) == before


@pytest.mark.parametrize(
    "fault",
    [
        "location_not_in_quote",
        "quote_not_in_document",
        "stale_hash",
        "wrong_offsets",
        "unprocessed_document",
    ],
)
async def test_ungrounded_or_stale_claim_location_is_withheld(session, fault):
    claim, document = await quoted_claim(session, "Grand Palace in Bangkok")
    data = dict(claim.structured_data)
    if fault == "location_not_in_quote":
        data["unresolved_location"] = "Grand Palace in Nadi"
    elif fault == "quote_not_in_document":
        document.clean_text = "This is an unrelated tourism page."
    elif fault == "stale_hash":
        data["extraction"] = {**data["extraction"], "clean_text_hash": "a" * 64}
    elif fault == "wrong_offsets":
        data["extraction"] = {**data["extraction"], "quote_start": 1}
    else:
        document.processing_status = "failed"
    claim.structured_data = data
    await session.flush()
    result = await resolve_claim(session, claim.id)
    assert result.location_id is None and result.reason == "ungrounded_location"


@pytest.mark.parametrize("sensitive", [False, True])
async def test_full_pipeline_creates_scoped_candidate_only_when_publicly_eligible(sensitive):
    case = next(c for c in load_corpus()["cases"] if c["id"] == "bangkok-landmark")
    client = AsyncMock()

    async def complete(**kwargs):
        data = Relevance(
            relevant=True,
            category="diversion",
            confidence=0.9,
            reason="False closure and shop diversion",
        )
        if kwargs["schema"] is not Relevance:
            data = ClaimBatch(
                claims=[
                    ExtractedClaim(
                        claim="A false palace closure and shop diversion were reported.",
                        evidence_quote=case["text"],
                        location="Grand Palace in Bangkok",
                        approach=[],
                        methods=["falsely said the palace was closed"],
                        warning_signs=[],
                        entities=[],
                        occurred_at=None,
                        first_hand=True,
                        confidence=0.9,
                        sensitive=sensitive,
                    )
                ]
            )
        return Completion(data=data, requests=1)

    client.complete.side_effect = complete
    rows = await run_case(
        case, RecordedClient({}, live=client), Settings().database_url.get_secret_value()
    )
    for row in rows:
        assert row["claims"] == row["resolved_claims"] == 1
        assert row["geography_check"] and row["lineage_check"]
        assert row["public_patterns"] == (0 if sensitive else 1)


async def test_previously_recorded_sensitive_claim_is_not_unheld_by_reprocessing():
    case = next(c for c in load_corpus()["cases"] if c["id"] == "bangkok-landmark")
    records = json.loads((DATA / "sarvam-recording.json").read_text())["records"]
    # Replay the previously observed sensitivity outcome as a controlled response,
    # not as a claimed live answer to the new prompt fingerprint.
    captured = next(
        row["completion"]["data"]
        for values in records.values()
        for row in values
        if row["completion"].get("data")
        and any(
            c.get("location") == "Grand Palace in Bangkok"
            for c in row["completion"]["data"].get("claims", [])
        )
    )
    client = AsyncMock()

    async def complete(**kwargs):
        data = (
            Relevance(
                relevant=True,
                category="diversion",
                confidence=0.9,
                reason="Source reports a diversion",
            )
            if kwargs["schema"] is Relevance
            else (ClaimBatch.model_validate(captured))
        )
        return Completion(data=data, requests=1)

    client.complete.side_effect = complete
    rows = await run_case(
        case, RecordedClient({}, live=client), Settings().database_url.get_secret_value()
    )
    assert all(r["geography_check"] and r["public_patterns"] == 0 for r in rows)
    assert rows[1]["llm_calls"] == 0


@pytest.mark.parametrize(
    "quote,expected",
    [
        ("At Grand Palace, a stranger falsely said the attraction was closed.", "Grand Palace"),
        ("In Bangkok, a driver demanded an extra payment.", "Bangkok"),
        ("In Lisbon, a driver demanded an extra payment.", None),
        ("In Bangkok, a tourist visited a market.", None),
        ("In Bangkok, a tourist was scammed in Lisbon.", None),
        ("In Bangkok, a visitor arrived. A driver overcharged me.", None),
        ("A driver overcharged me.", None),
    ],
)
async def test_recover_web_place_only_from_grounded_prefix(session, quote, expected):
    from app.db.web_geography import recover_place

    parent = await place(session, "Bangkok")
    claim, doc = await quoted_claim(session, None, quote=quote)
    original = await resolve_claim(session, claim.id, parent_id=parent.id)
    result = await recover_place(session, claim.id, parent.id, original)
    assert result.text == expected
    assert claim.structured_data["publication_status"] == "held"
    assert claim.structured_data["location"] is None
    if expected:
        span = claim.structured_data["location_source"]
        assert doc.clean_text[span["start"] : span["end"]] == expected
        assert claim.location_id == (await place(session, expected)).id
    else:
        assert claim.location_id is None


@pytest.mark.parametrize(
    ("prefix", "place_name", "method"),
    [
        ("Travel guide. In Lisbon, ", "Lisbon", "sentence_prefix"),
        ("Travel guide\nTaxi scams at Lisbon Airport\n", "Lisbon Airport", "section_heading"),
        ("Scams in Lisbon\nSomewhere else\n", None, None),
        ("Scams in Bangkok\n", None, None),
        ("Lisbon travel information\n", None, None),
        ("Scams in Lisbon\n\n", None, None),
    ],
)
async def test_adjacent_geography_is_exact_and_preserves_held_quote(
    session, prefix, place_name, method
):
    from app.db.web_geography import recover_place

    parent = await place(session, "Lisbon")
    quote = "A driver demanded double the agreed fare."
    claim, doc = await quoted_claim(session, None, quote=quote)
    doc.clean_text = prefix + quote
    doc.clean_text_hash = hashlib.sha256(doc.clean_text.encode()).hexdigest()
    claim.structured_data = {
        **claim.structured_data,
        "extraction": {
            "quote_start": len(prefix),
            "quote_end": len(doc.clean_text),
            "clean_text_hash": doc.clean_text_hash,
        },
    }
    await session.flush()
    original = await resolve_claim(session, claim.id, parent_id=parent.id)
    result = await recover_place(session, claim.id, parent.id, original)
    assert result.text == place_name
    assert claim.structured_data["evidence_quote"] == quote
    assert claim.structured_data["publication_status"] == "held"
    if place_name:
        span = claim.structured_data["location_source"]
        assert span["method"] == method
        assert doc.clean_text[span["start"] : span["end"]] == place_name
        assert span["end"] <= len(prefix)
    else:
        assert claim.location_id is None


@pytest.mark.parametrize(
    ("context", "expected"),
    [
        ("This guide covers taxi scams in Lisbon. Drivers may refuse the meter. ", "Lisbon"),
        ("This guide covers taxi scams in Lisbon. We also visited Porto. ", None),
        ("This guide covers ticket scams in Lisbon. Drivers may refuse the meter. ", None),
        ("This guide covers taxi scams in Bangkok. Drivers may refuse the meter. ", None),
        ("This guide covers taxi scams in Lisbon.\nThis guide covers taxi scams in Porto.\n", None),
        ("Lisbon travel guide. Drivers may refuse the meter. ", None),
    ],
)
async def test_document_scope_is_grounded_and_topic_specific(session, context, expected):
    from app.db.web_geography import recover_place

    parent = await place(session, "Lisbon")
    quote = "A taxi driver demanded double the agreed fare."
    claim, doc = await quoted_claim(session, None, quote=quote)
    doc.clean_text = context + quote
    doc.clean_text_hash = hashlib.sha256(doc.clean_text.encode()).hexdigest()
    claim.structured_data = {
        **claim.structured_data,
        "extraction": {
            "quote_start": len(context),
            "quote_end": len(doc.clean_text),
            "clean_text_hash": doc.clean_text_hash,
        },
    }
    await session.flush()
    original = await resolve_claim(session, claim.id, parent_id=parent.id)
    result = await recover_place(session, claim.id, parent.id, original)
    assert result.text == expected
    if expected:
        ref = claim.structured_data["location_source"]
        assert ref["method"] == "document_scope"
        assert doc.clean_text[ref["support_start"] : ref["support_end"]] == (
            "This guide covers taxi scams in Lisbon."
        )
        assert claim.structured_data["publication_status"] == "held"
    else:
        assert claim.location_id is None


@pytest.mark.parametrize(
    ("prefix", "expected", "reason"),
    [
        ("Lisbon airport taxi scams: avoiding overcharges\nTravel tips.\n", "Lisbon Airport", None),
        (
            "Visiting the city\nLisbon safety tips\nLisbon visitors should be alert.\n",
            "Lisbon",
            None,
        ),
        ("Taxi scams in Lisbon and Porto\nTravel tips.\n", None, "ambiguous_heading"),
        ("Taxi scams in Lisbon\nPorto is another example.\n", None, "conflicting_scope"),
        ("Ticket scams in Lisbon\nTravel tips.\n", None, "topic_mismatch"),
        ("Taxi scams in Bangkok\nTravel tips.\n", None, "outside_requested_hierarchy"),
        ("Travel tips.\n", None, "no_scope_heading"),
        ("Lisbon safety tips\nScams in Lisbon\nMore advice.\n", "Lisbon", None),
        ("Lisbon taxi scams\nTourists in Lisbon should check fares.\n", "Lisbon", None),
        ("Lisbon taxi scams\nTourists in Othercity should check fares.\n", None, "scope_shift"),
    ],
)
async def test_preclassified_document_scope(session, prefix, expected, reason):
    from app.db.document_geography import classify_document
    from app.db.web_geography import recover_place

    parent = await place(session, "Lisbon")
    quote = "The taxi driver leaves the meter off and demands an inflated fare."
    claim, doc = await quoted_claim(session, None, quote=quote)
    doc.clean_text = prefix + quote
    doc.clean_text_hash = hashlib.sha256(doc.clean_text.encode()).hexdigest()
    claim.structured_data = {
        **claim.structured_data,
        "extraction": {
            "quote_start": len(prefix),
            "quote_end": len(doc.clean_text),
            "clean_text_hash": doc.clean_text_hash,
        },
    }
    await session.flush()
    index = await classify_document(session, doc.clean_text, doc.clean_text_hash)
    original = await resolve_claim(session, claim.id, parent_id=parent.id)
    diagnostic = {}
    result = await recover_place(
        session, claim.id, parent.id, original, geography=index, diagnostic=diagnostic
    )
    assert diagnostic.get("reason") == reason
    assert claim.structured_data["publication_status"] == "held"
    if expected:
        assert result.hierarchy[-1].name == expected
        assert diagnostic["confidence"] == "contextual"
        source = claim.structured_data["location_source"]
        assert source["support_end"] <= len(prefix)
        assert doc.clean_text[source["start"] : source["end"]].casefold() == expected.casefold()
    else:
        assert result.location_id is None
