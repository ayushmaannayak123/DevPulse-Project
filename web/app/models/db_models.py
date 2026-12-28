from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class CachedAnalysis(Base):
    __tablename__ = "cached_analyses"

    # normalized "owner/name" (lowercased) — the cache key
    full_name: Mapped[str] = mapped_column(String(255), primary_key=True)
    response_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class CachedSearch(Base):
    __tablename__ = "cached_searches"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)  # sha256 of the normalized request
    response_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )


class SharedReport(Base):
    """A frozen snapshot behind a public share link. Created only from results the server itself
    produced (never from client-supplied payloads), and kept until deleted."""

    __tablename__ = "shared_reports"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))  # "search" | "analysis"
    payload_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
