from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.db_models import CachedAnalysis, CachedSearch
from app.models.schemas import RepoAnalysisResponse, SearchResponse


KEEP_ANALYSES_DAYS = 60


def normalize_cache_key(owner: str, name: str) -> str:
    return f"{owner.lower()}/{name.lower()}"


def _is_fresh(created_at: datetime, ttl_hours: float) -> bool:
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created_at <= timedelta(hours=ttl_hours)


async def _upsert(session: AsyncSession, row) -> None:
    try:
        await session.merge(row)
        await session.commit()
    except IntegrityError:
        # Two visitors asked for the same thing at once and the other one saved first. Its answer is as good.
        await session.rollback()


async def prune_cache(session: AsyncSession) -> None:
    """Drops old entries so a free database does not fill up. Share links are never deleted.
    Analyses outlive their TTL because README badges still read them."""
    now = datetime.now(timezone.utc)
    await session.execute(delete(CachedSearch).where(
        CachedSearch.created_at < now - timedelta(hours=get_settings().search_cache_ttl_hours)))
    await session.execute(delete(CachedAnalysis).where(CachedAnalysis.created_at < now - timedelta(days=KEEP_ANALYSES_DAYS)))
    await session.commit()


async def get_latest_analysis(session: AsyncSession, cache_key: str) -> Optional[RepoAnalysisResponse]:
    """The last saved analysis, however old. Used for badges, which must never trigger new work."""
    row = await session.get(CachedAnalysis, cache_key)
    return RepoAnalysisResponse.model_validate_json(row.response_json) if row else None


async def get_cached_analysis(session: AsyncSession, cache_key: str) -> Optional[RepoAnalysisResponse]:
    row = await session.get(CachedAnalysis, cache_key)
    if row is None or not _is_fresh(row.created_at, get_settings().cache_ttl_hours):
        return None
    return RepoAnalysisResponse.model_validate_json(row.response_json)


async def get_cached_many(session: AsyncSession, keys: list[str]) -> dict[str, RepoAnalysisResponse]:
    """One query for many repos (instead of one round trip each)."""
    if not keys:
        return {}
    ttl = get_settings().cache_ttl_hours
    rows = (await session.execute(select(CachedAnalysis).where(CachedAnalysis.full_name.in_(keys)))).scalars()
    return {
        r.full_name: RepoAnalysisResponse.model_validate_json(r.response_json)
        for r in rows
        if _is_fresh(r.created_at, ttl)
    }


async def store_analysis(session: AsyncSession, cache_key: str, response: RepoAnalysisResponse) -> None:
    await _upsert(session, CachedAnalysis(
        full_name=cache_key, response_json=response.model_dump_json(), created_at=datetime.now(timezone.utc)))


async def get_cached_search(session: AsyncSession, key: str) -> Optional[SearchResponse]:
    row = await session.get(CachedSearch, key)
    if row is None or not _is_fresh(row.created_at, get_settings().search_cache_ttl_hours):
        return None
    return SearchResponse.model_validate_json(row.response_json)


async def store_search(session: AsyncSession, key: str, response: SearchResponse) -> None:
    await _upsert(session, CachedSearch(
        key=key, response_json=response.model_dump_json(), created_at=datetime.now(timezone.utc)))


async def create_share(session: AsyncSession, kind: str, payload_json: str) -> str:
    import secrets

    from app.models.db_models import SharedReport

    share_id = secrets.token_urlsafe(8)  # 64 bits of randomness: unguessable, 11 URL-safe chars
    session.add(SharedReport(id=share_id, kind=kind, payload_json=payload_json))
    await session.commit()
    return share_id


async def get_share(session: AsyncSession, share_id: str):
    from app.models.db_models import SharedReport

    return await session.get(SharedReport, share_id)
