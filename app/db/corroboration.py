"""Use eligible public evidence for discovery hints only."""

import re

from sqlalchemy import select

from app.acquisition import host_key
from app.models import Claim, Evidence, Hypothesis, Source
from app.services.public_evidence import eligible, join_evidence

# Never send generated claims, quoted text, identities or private reports to search.
TOPICS = {
    "taxi": r"taxi|cab|meter|fare",
    "ticket": r"ticket|admission",
    "rental": r"rental|scooter",
    "pickpocket": r"pickpocket\w*",
    "currency exchange": r"exchange|currency",
    "card payment": r"card|atm",
    "false closure": r"closure|closed",
    "tour guide": r"guide|tour",
}


def matches(topic, text):
    return bool(re.search(r"\b(?:" + TOPICS[topic] + r")s?\b", text, re.I))


async def priorities(session, target_id):
    rows = await session.execute(
        join_evidence(
            select(
                Hypothesis.id,
                Hypothesis.category,
                Hypothesis.canonical_description,
                Source.canonical_url,
            )
        )
        .join(Hypothesis, Hypothesis.id == Evidence.hypothesis_id)
        .where(
            Hypothesis.primary_location_id == target_id,
            Hypothesis.status.in_(["candidate", "active", "disputed"]),
            Hypothesis.merged_into_id.is_(None),
            Evidence.stance == "supports",
            Source.source_type != "user_report",
            Source.canonical_url.is_not(None),
            eligible(),
        )
        .order_by(Hypothesis.confidence_score.asc().nullsfirst(), Hypothesis.id, Evidence.id)
        .limit(200)
    )
    groups = {}
    for identity, category, description, url in rows:
        host = host_key(url)
        if host:
            groups.setdefault(identity, (f"{category} {description}", set()))[1].add(host)
    for text, hosts in groups.values():
        if len(hosts) == 1:
            for topic in TOPICS:
                if matches(topic, text):
                    return topic, hosts
    return None, set()


async def public_support(session, claim_id):
    return await session.scalar(
        join_evidence(select(Evidence.id))
        .join(Hypothesis, Hypothesis.id == Evidence.hypothesis_id)
        .where(
            Claim.id == claim_id,
            Evidence.stance == "supports",
            eligible(),
            Hypothesis.status.in_(["candidate", "active", "disputed"]),
            Hypothesis.merged_into_id.is_(None),
        )
        .limit(1)
    )
