"""Recover omitted geography from the source sentence or its adjacent section heading."""

import hashlib
import re

from sqlalchemy import select

from app.db.document_geography import attribute
from app.db.resolution import resolve_location
from app.models import Claim, ClaimExtraction, Document, Evidence
from app.models.document import DocumentStatus
from app.models.location import LocationType

_ANCHOR = re.compile(
    r"^(?:in|at) (?P<place>[^,;.!?\n]{2,100}),\s+"
    r"(?:(?:a|an|the|some) )?(?:taxi drivers?|drivers?|strangers?|vendors?|sellers?|"
    r"tourists?|visitors?|I|we|they)\b",
    re.I,
)
_ACT = re.compile(r"\b(?:falsely|deceived|scammed|overcharged|demanded|tricked|stole)\b", re.I)
_CONFLICT = re.compile(r"\b(?:in|at|near|from|outside|inside|around|towards?|via|to)\b", re.I)


_LEAD = re.compile(r"(?:^|[.!?\n])\s*(?:in|at) (?P<place>[^,;.!?\n]{2,100}),[ \t]+\Z", re.I)
_HEADING = re.compile(
    r"(?:^|\n)[ \t#]*(?:taxi scams?|tourist scams?|scams?|tourist fraud|travel scams?|"
    r"taxi overcharging|pickpocketing) (?:in|at) (?P<place>[^,;.!?\n:#]{2,100}?)"
    r"[: \t]*\r?\n[ \t]*\Z",
    re.I,
)
_OTHER_SCOPE = re.compile(
    r"\b(?:elsewhere|instead|abroad|previously|another|other|between|across|visited|"
    r"visiting|arrived|left|travelled|traveled|departed|toward|trip|tripadvisor)\b",
    re.I,
)


def source_place(text, quote, start):
    if not _ACT.search(quote) or re.search(r"[.!?;\n]", quote.rstrip(".!?")):
        return None
    match = _ANCHOR.match(quote)
    if match:
        if _CONFLICT.search(quote, match.end()):
            return None
        return "quote_prefix", match.group("place"), start + match.start("place")
    # Outside the quote, require a unique, directly attached statement. Never use
    # page titles, URL slugs, distant mentions or the requested search location.
    if (
        _CONFLICT.search(quote)
        or _OTHER_SCOPE.search(quote)
        or re.search(r"\b[A-Z][a-zA-Z]{2,}", quote[1:])
        or not re.match(
            r"(?i)^(?:a |the |an |some )?(?:taxi drivers?|drivers?|strangers?|"
            r"vendors?|sellers?|tourists?|visitors?|I|we)\b",
            quote,
        )
        or text.find(quote) != text.rfind(quote)
    ):
        return None
    for method, pattern in (("sentence_prefix", _LEAD), ("section_heading", _HEADING)):
        match = pattern.search(text, max(0, start - 200), start)
        if match:
            return method, match.group("place"), match.start("place")
    return None


# An article classification needs a source declaration, plus a matching
# mechanism in the claim. Do not use the search label, URL or page title.
_DECLARATION = re.compile(
    r"(?im)^[ \t]*(?:this (?:article|guide|report) (?:covers|describes|examines)|"
    r"here are) (?:the )?(?:most )?(?:common )?"
    r"(?P<topic>taxi scams?|ticket scams?|rental scams?|pickpocketing|"
    r"tourist scams?|travel scams?) "
    r"(?:in|at) (?P<place>[^,;.!?\r\n:]{2,100})[.:!](?=\s|$)"
)
_LOCAL_ACT = re.compile(
    r"\b(?:scams?|fraud|falsely|fake|deceived|scammed|overcharg\w*|"
    r"rigged|cheated|tricked|stole|pickpocket\w*|demanded double)\b",
    re.I,
)
_SCOPE_SHIFT = re.compile(
    r"\b(?:elsewhere|another|outside|abroad|previously|between|across|instead|"
    r"from|near|around|inside|at|in|via|towards?)\b|\bto\s+[A-Z]",
    re.I,
)


def document_scope(text, quote, start):
    """Accept a unique, bounded explicit scope across intervening prose."""
    declarations = list(_DECLARATION.finditer(text, 0, 4096))
    if len(declarations) != 1 or text.find(quote) != text.rfind(quote):
        return None
    declaration = declarations[0]
    if not 0 <= start - declaration.end() <= 2400 or not _LOCAL_ACT.search(quote):
        return None
    topic = declaration.group("topic").lower().split()[0]
    if topic in {"tourist", "travel"}:
        if not re.search(
            r"\b(?:taxi|ticket|driver|tourist|rental|fare|pickpocket)\w*\b", quote, re.I
        ):
            return None
    elif not re.search(r"\b" + topic + r"\w*\b", quote, re.I):
        return None
    span = text[declaration.end() : start + len(quote)]
    if _SCOPE_SHIFT.search(span) or re.search(r"(?m)^[ \t]*#|^.{1,100}:$|[?;]", span):
        return None
    # A different named subject or section defeats inheritance.
    neutral = {
        "Drivers",
        "Taxi",
        "Visitors",
        "Travelers",
        "Tourists",
        "The",
        "Some",
        "One",
        "They",
        "Beware",
        "Watch",
        "This",
        "We",
        "Avoid",
        "Always",
        "Never",
    }
    if any(word not in neutral for word in re.findall(r"\b[A-Z][^\W\d_]+", span)):
        return None
    return "document_scope", declaration.group("place"), declaration.start("place")


async def recover_place(session, identity, parent_id, original, *, geography=None, diagnostic=None):
    def reject(reason):
        if diagnostic is not None:
            diagnostic.update(outcome="unresolved", reason=reason)
        return original

    if original is None or not parent_id:
        return reject("missing_target_or_claim")
    if original.location_id:
        if diagnostic is not None:
            diagnostic.update(outcome="resolved", method=original.method, confidence="direct")
        return original
    if original.reason != "missing_location":
        return reject(original.reason or original.status)
    claim = await session.scalar(
        select(Claim)
        .where(Claim.id == identity)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    data = claim.structured_data
    quote = data.get("evidence_quote")
    if not isinstance(quote, str) or data.get("location") or data.get("unresolved_location"):
        return reject("invalid_or_explicit_location")
    lineage = data.get("extraction", {})
    start, end = lineage.get("quote_start"), lineage.get("quote_end")
    document = await session.get(Document, claim.document_id)
    if (
        not document
        or document.processing_status != DocumentStatus.PROCESSED
        or not document.clean_text
        or type(start) is not int
        or type(end) is not int
        or not 0 <= start < end <= len(document.clean_text)
        or document.clean_text[start:end] != quote
        or lineage.get("clean_text_hash") != document.clean_text_hash
        or document.clean_text_hash != hashlib.sha256(document.clean_text.encode()).hexdigest()
    ):
        return reject("invalid_quote_lineage")
    source = source_place(document.clean_text, quote, start) or document_scope(
        document.clean_text, quote, start
    )
    context = {}
    anchor = None
    if source is None:
        if not geography:
            return reject("no_source_anchor")
        if geography.get("text_hash") != document.clean_text_hash:
            return reject("stale_document_scope")
        anchor, reason = attribute(geography, document.clean_text, quote, start)
        if not anchor:
            return reject(reason)
        method, offset = anchor["method"], anchor["start"]
        text = document.clean_text[offset : anchor["end"]]
        context = {
            k: anchor[k]
            for k in ("support_start", "support_end", "corroborating_start", "corroborating_end")
            if k in anchor
        }
    else:
        method, text, offset = source
    result = await resolve_location(session, text, create_provisional=False, allow_qualified=False)
    if result.status != "resolved":
        return reject(result.reason or result.status)
    if anchor and str(result.location_id) != anchor["id"]:
        return reject("catalogue_changed")
    if parent_id not in {node.id for node in result.hierarchy}:
        return reject("outside_requested_hierarchy")
    confidence = "direct" if method in {"quote_prefix", "quote_mention"} else "contextual"
    if diagnostic is not None:
        diagnostic.update(outcome="resolved", method=method, confidence=confidence)
    if method == "document_scope":
        declaration = _DECLARATION.search(document.clean_text)
        context = {"support_start": declaration.start(), "support_end": declaration.end()}
    claim.location_id = result.location_id
    claim.structured_data = {
        **data,
        "location_resolution": result.model_dump(mode="json"),
        "location_source": {
            **context,
            "method": method,
            "confidence": confidence,
            "start": offset,
            "end": offset + len(text),
        },
    }
    await session.flush()
    return result


async def expand_landmarks(session, run, text):
    """Project one joint statement onto sibling POIs, keeping one extraction and source."""
    if not re.search(r"\s+(?:and|&)\s+", run.passage_text, re.I):
        return
    claim = await session.scalar(
        select(Claim)
        .where(Claim.extraction_id == run.id, Claim.claim_index == 0, Claim.location_id.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not claim:
        return
    data = claim.structured_data
    phrase = data.get("location")
    quote = data.get("evidence_quote")
    if not isinstance(phrase, str) or not isinstance(quote, str) or data.get("location_mentions"):
        return
    parts = re.split(r",\s+(?:and\s+)?|\s+(?:and|&)\s+", phrase, flags=re.I)
    if not 2 <= len(parts) <= 3 or not all(part.strip() for part in parts):
        return
    lineage = data.get("extraction", {})
    start = lineage.get("quote_start")
    if (
        type(start) is not int
        or not run.passage_start <= start < run.passage_end
        or start + len(quote) != lineage.get("quote_end")
        or start + len(quote) > run.passage_end
        or text[start : start + len(quote)] != quote
        or lineage.get("clean_text_hash") != run.clean_text_hash
        or quote.count(phrase) != 1
        or not re.search(
            r"\b(?:at|near|around|outside|inside) (?:the )?\Z", quote[: quote.index(phrase)], re.I
        )
        or data.get("publication_status") not in {"held", "unreviewed"}
    ):
        return
    if await session.scalar(select(Evidence.id).where(Evidence.claim_id == claim.id).limit(1)):
        return
    mentions = []
    parent = None
    offset = quote.index(phrase)
    for part in parts:
        place = await resolve_location(
            session, part, create_provisional=False, allow_qualified=False
        )
        if (
            place.status != "resolved"
            or len(place.hierarchy) < 2
            or place.hierarchy[-1].type != LocationType.POINT_OF_INTEREST
        ):
            return
        if parent is not None and parent != place.hierarchy[-2].id:
            return
        parent = place.hierarchy[-2].id
        offset = quote.index(part, offset)
        mentions.append(
            dict(
                text=part,
                location_id=str(place.location_id),
                start=start + offset,
                end=start + offset + len(part),
            )
        )
        offset += len(part)
    if len({m["location_id"] for m in mentions}) != len(parts):
        return
    locked = await session.scalar(
        select(ClaimExtraction)
        .where(ClaimExtraction.id == run.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked.claim_count != 1:
        return
    for i, part in enumerate(parts):
        row = claim
        if i:
            row = Claim(
                document_id=claim.document_id,
                extraction_id=run.id,
                claim_index=i,
                claim_text=claim.claim_text,
                normalized_claim=claim.normalized_claim,
                claim_type=claim.claim_type,
                occurred_at=claim.occurred_at,
                extraction_confidence=claim.extraction_confidence,
            )
            session.add(row)
        row.structured_data = {
            **data,
            "location": part,
            "unresolved_location": part,
            "joint_location": phrase,
            "location_mentions": mentions,
            "location_source": {"method": "joint_landmarks", **mentions[i]},
        }
        row.structured_data.pop("location_resolution", None)
    locked.claim_count = len(parts)
    await session.flush()
