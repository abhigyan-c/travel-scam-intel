"""Classify source text independently of the requested destination or model output."""

import hashlib
import re
from collections import defaultdict

from sqlalchemy import select

from app.models import Location, LocationAlias

VERSION = "document-scope-v1"
_RISK = re.compile(
    r"\b(?:safety|scams?|rip[ -]?offs?|overcharg\w*|fraud|pickpocket\w*|"
    r"taxi violations?|taxi offences?|warnings?|tourist traps?)\b",
    re.I,
)
_ACT = re.compile(
    r"\b(?:scams?|fraud|deceiv\w+|falsely|fake|stole|stolen|overcharg\w*|"
    r"meter (?:is |was )?(?:either )?(?:not (?:switched on|started)|off|broken)|"
    r"pickpocket\w*|rigged|tricked|manipulat\w*|demanded double|refused the meter)\b",
    re.I,
)
_SHIFT = re.compile(
    r"\b(?:elsewhere|another city|other cities|abroad|outside|between|"
    r"unlike|compared (?:to|with)|instead|nearby towns?)\b",
    re.I,
)
_TOPIC = re.compile(
    r"\b(taxi|ticket|rental|pickpocket|card|fare|meter|driver|restaurant|appetizer|tourist)\w*\b",
    re.I,
)


async def gazetteer(session):
    if VERSION in session.info:
        return session.info[VERSION]
    names = defaultdict(set)
    rows = await session.execute(
        select(Location.canonical_name, Location.id)
        .where(Location.is_provisional.is_(False))
        .union_all(
            select(LocationAlias.normalized_alias, LocationAlias.location_id)
            .join(Location, Location.id == LocationAlias.location_id)
            .where(Location.is_provisional.is_(False))
        )
    )
    for name, identity in rows:
        if 3 <= len(name) <= 200:
            names[name.casefold()].add(str(identity))
    names = dict(names)
    pattern = re.compile(
        r"(?<!\w)(?:"
        + "|".join(map(re.escape, sorted(names, key=lambda key: (-len(key), key))))
        + r")(?!\w)",
        re.I,
    )
    session.info[VERSION] = pattern, names
    return pattern, names


def topics(text):
    return {
        "taxi"
        if key.lower() in {"fare", "meter", "driver"}
        else "restaurant"
        if key.lower() == "appetizer"
        else key.lower()
        for key in _TOPIC.findall(text)
    } - {"tourist"}


async def classify_document(session, text, digest):
    """Store offsets and fixed diagnostics only, never a copy of untrusted text."""
    result = dict(version=VERSION, text_hash=digest, anchors=[], mentions=[], codes=[])
    if not text or hashlib.sha256(text.encode()).hexdigest() != digest:
        result["codes"].append("invalid_document_hash")
        return result
    pattern, names = await gazetteer(session)
    scanned = text[:64000]
    for match in pattern.finditer(scanned):
        if len(result["mentions"]) >= 256:
            result["codes"].append("mention_limit")
            scanned = scanned[: match.start()]
            break
        ids = names.get(match.group().casefold(), set())
        result["mentions"].append(
            dict(
                start=match.start(), end=match.end(), id=next(iter(ids)) if len(ids) == 1 else None
            )
        )
    result["scanned"] = len(scanned)
    if not result["mentions"]:
        result["codes"].append("no_catalogue_mention")
        return result
    start = 0
    for line in scanned.splitlines(keepends=True):
        end = start + len(line.rstrip())
        if 0 < end - start <= 160 and _RISK.search(line):
            hits = [m for m in result["mentions"] if start <= m["start"] < end]
            if hits:
                if len({m["id"] for m in hits}) != 1 or not hits[0]["id"] or _SHIFT.search(line):
                    result["codes"].append("ambiguous_heading")
                    result["anchors"].append(dict(id=None, support_start=start, support_end=end))
                else:
                    result["anchors"].append(
                        dict(
                            **hits[0],
                            support_start=start,
                            support_end=end,
                            method="document" if start < 250 else "section",
                        )
                    )
        start += len(line)
    if not result["anchors"]:
        result["codes"].append("no_scope_heading")
    result["codes"] = sorted(set(result["codes"]))
    return result


def attribute(index, text, quote, start):
    end = start + len(quote)
    if end > index["scanned"]:
        return None, "outside_classified_range"
    if text.find(quote) != text.rfind(quote):
        return None, "duplicate_quote"
    if not _ACT.search(quote):
        return None, "no_explicit_mechanism"
    direct = [m for m in index["mentions"] if start <= m["start"] and m["end"] <= end]
    if direct:
        if len({m["id"] for m in direct}) != 1 or not direct[0]["id"]:
            return None, "conflicting_quote_places"
        hit = direct[0]
        before = text[start : hit["start"]]
        after = text[hit["end"] : end]
        if (
            not _SHIFT.search(quote)
            and (
                re.search(r"\b(?:in|at|near|around) (?:the )?$", before, re.I)
                or not before.strip()
                and re.match(r" (?:taxi|ticket|rental|pickpocket)", after, re.I)
            )
            and not re.search(r"[.!?;\n]", quote.rstrip(".!?"))
        ):
            return dict(**hit, method="quote_mention", support_start=start, support_end=end), None
        return None, "unclear_quote_relation"
    anchor = next((a for a in reversed(index["anchors"]) if a["support_end"] <= start), None)
    if not anchor or not anchor["id"]:
        return None, "ambiguous_heading" if anchor else "no_scope_heading"
    if start - anchor["support_end"] > 3200:
        return None, "scope_too_distant"
    nearby = [m for m in index["mentions"] if anchor["support_end"] <= m["start"] < start]
    if any(m["id"] != anchor["id"] for m in nearby):
        return None, "conflicting_scope"
    # Repeated references to the same place are corroborating context. Leave
    # unmatched proper nouns in place so a change to an unknown city still blocks.
    context = text[anchor["support_end"] : end]
    for m in reversed(nearby):
        i, j = m["start"] - anchor["support_end"], m["end"] - anchor["support_end"]
        context = context[:i] + "place" + context[j:]
    if _SHIFT.search(context) or re.search(r"(?m)^\s*#|\b(?:in|at|near|from|to) [A-Z]", context):
        return None, "scope_shift"
    heading = text[anchor["support_start"] : anchor["support_end"]]
    if not topics(quote) or topics(heading) and not topics(heading).intersection(topics(quote)):
        return None, "topic_mismatch"
    if not nearby and not topics(heading):
        preceding = [a for a in index["anchors"] if a["support_end"] <= anchor["support_start"]]
        if not preceding or preceding[-1]["id"] != anchor["id"]:
            return None, "uncorroborated_heading"
        previous = preceding[-1]
        if start - previous["support_start"] > 3200 or any(
            m["id"] != anchor["id"]
            for m in index["mentions"]
            if previous["support_start"] <= m["start"] < start
        ):
            return None, "conflicting_scope"
        anchor = {
            **anchor,
            "corroborating_start": previous["support_start"],
            "corroborating_end": previous["support_end"],
        }
    return anchor, None
