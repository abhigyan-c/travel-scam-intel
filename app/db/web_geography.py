"""Recover omitted place fields only from an explicit locative in the retained quote."""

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
    match = _ANCHOR.match(quote)
    if not match or not _ACT.search(quote) or _CONFLICT.search(quote, match.end()):
        return original
    if re.search(r"[.!?;\n]", quote.rstrip(".!?")):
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
    text = match.group("place")
    result = await resolve_location(session, text, create_provisional=False, allow_qualified=False)
    if result.status != "resolved" or parent_id not in {node.id for node in result.hierarchy}:
        return original
    claim.location_id = result.location_id
    claim.structured_data = {
        **data,
        "location_resolution": result.model_dump(mode="json"),
        "location_source": {
            "method": "quote_prefix",
            "start": start + match.start("place"),
            "end": start + match.end("place"),
        },
    }
    await session.flush()
    return result
