from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode


def normalize_database_url(url: str) -> str:
    """Accepts the URL as hosts hand it out (postgres://, postgresql://, sslmode=require,
    channel_binding=...) and converts it to what the asyncpg driver needs. Other URLs
    (e.g. sqlite+aiosqlite:///...) pass through untouched."""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    if not url.startswith("postgresql+asyncpg://") or "?" not in url:
        return url
    base, _, raw_query = url.partition("?")
    query = dict(parse_qsl(raw_query))
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    if sslmode and "ssl" not in query:
        query["ssl"] = sslmode
    return f"{base}?{urlencode(query)}" if query else base


SEARCH_PIPELINE_VERSION = 2  # bump when ranking logic changes so stale cached searches are ignored


def search_cache_key(problem: str, limit: int, constraints: dict | None, exclude: list[str]) -> str:
    payload = {
        "v": SEARCH_PIPELINE_VERSION,
        "q": " ".join(problem.lower().split()),
        "limit": limit,
        "c": constraints or {},
        "x": sorted(e.lower() for e in exclude),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


class TTLCache:
    """Tiny in-process cache with per-entry expiry and LRU eviction. `clock` is injectable for tests."""

    def __init__(self, ttl_seconds: float, max_items: int, clock: Callable[[], float] = time.monotonic):
        self._ttl, self._max, self._clock = ttl_seconds, max_items, clock
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any:
        item = self._data.get(key)
        if item is None:
            return None
        expires, value = item
        if expires < self._clock():
            del self._data[key]
            return None
        self._data.move_to_end(key)
        return value

    def set(self, key: str, value: Any) -> None:
        self._data[key] = (self._clock() + self._ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self._max:
            self._data.popitem(last=False)
