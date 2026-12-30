"""Recover omitted geography from the source sentence or its adjacent section heading."""

import hashlib
import re

from sqlalchemy import select

from app.db.resolution import resolve_location
from app.models import Claim, Document
from app.models.document import DocumentStatus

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


async def recover_place(session, identity, parent_id, original):
    if original is None or original.reason != "missing_location" or not parent_id:
        return original
    claim = await session.scalar(
        select(Claim)
        .where(Claim.id == identity)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    data = claim.structured_data
    quote = data.get("evidence_quote")
    if not isinstance(quote, str) or data.get("location") or data.get("unresolved_location"):
        return original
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
        return original
    source = source_place(document.clean_text, quote, start)
    if source is None:
        return original
    method, text, offset = source
    result = await resolve_location(session, text, create_provisional=False, allow_qualified=False)
    if result.status != "resolved" or parent_id not in {node.id for node in result.hierarchy}:
        return original
    claim.location_id = result.location_id
    claim.structured_data = {
        **data,
        "location_resolution": result.model_dump(mode="json"),
        "location_source": {
            "method": method,
            "start": offset,
            "end": offset + len(text),
        },
    }
    await session.flush()
    return result
