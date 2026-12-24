"""Apply deployment write permissions before resolving user or provider input."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db import resolution


def _allow_creation(session: AsyncSession, requested: bool) -> bool:
    return requested and not session.get_bind().get_execution_options().get("catalogue_only")


async def resolve_location(
    session: AsyncSession, text: str | None, *, create_provisional: bool = True, **context
) -> resolution.LocationResolution:
    return await resolution.resolve_location(
        session, text, create_provisional=_allow_creation(session, create_provisional), **context
    )


async def resolve_claim(
    session: AsyncSession, claim_id: UUID, *, create_provisional: bool = True, **context
) -> resolution.LocationResolution | None:
    return await resolution.resolve_claim(
        session,
        claim_id,
        create_provisional=_allow_creation(session, create_provisional),
        **context,
    )
