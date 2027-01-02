"""Shared HTTP accessibility, independent of the credibility of a publisher."""

import hashlib
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, select
from sqlalchemy.dialects.postgresql import insert

from app.models.document import Document, DocumentStatus
from app.models.source import AcquisitionHost as Host
from app.models.source import Source
from app.processing import PROCESSING_VERSION


async def cooling_hosts(session, hosts):
    if not hosts:
        return set()
    return set(
        await session.scalars(
            select(Host.host).where(Host.host.in_(hosts), Host.retry_after > datetime.now(UTC))
        )
    )


async def record(session, host, outcome):
    # Atomic increments across workers. A single private page never bans a domain.
    now = datetime.now(UTC)
    counts = {
        key: int(key == outcome) for key in ("ready", "denied", "empty", "rate_limited", "failed")
    }
    if not host or not any(counts.values()):
        return
    denied = outcome in {"denied", "empty"}
    retry = now + timedelta(hours=1) if outcome == "rate_limited" else None
    ready = now if outcome == "ready" else None
    stmt = insert(Host).values(
        host=host,
        **counts,
        last_attempt=now,
        streak=int(denied),
        retry_after=retry,
        last_ready=ready,
    )
    changes = {outcome: getattr(Host, outcome) + 1, "last_attempt": now}
    if denied:
        recent = Host.last_attempt >= now - timedelta(days=1)
        changes.update(
            streak=case((recent, Host.streak + 1), else_=1),
            retry_after=case(
                (recent & (Host.streak >= 1), now + timedelta(hours=6)),
                else_=Host.retry_after,
            ),
        )
    elif ready:
        changes.update(streak=0, last_ready=ready, retry_after=None)
    elif retry:
        changes.update(retry_after=retry)
    retry_after = await session.scalar(
        stmt.on_conflict_do_update(index_elements=[Host.host], set_=changes).returning(
            Host.retry_after
        )
    )
    return retry_after is not None and retry_after > now


async def historical_document(session, url):
    # Never substitute another URL or reach behind a newer, unusable version.
    doc = await session.scalar(
        select(Document)
        .join(Source)
        .where(Source.canonical_url == url)
        .order_by(Document.retrieved_at.desc(), Document.id.desc())
        .limit(1)
    )
    if doc is None:
        return None
    processing = doc.document_metadata.get("processing", {})
    if (
        doc.processing_status == DocumentStatus.PROCESSED
        and processing.get("version") == PROCESSING_VERSION
        and processing.get("eligible_for_extraction")
        and doc.clean_text
        and doc.clean_text_hash == hashlib.sha256(doc.clean_text.encode()).hexdigest()
    ):
        return doc
    return None
