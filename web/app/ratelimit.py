"""Small in-memory sliding-window rate limiter.

Protects the public deployment's GitHub and LLM quota from a single noisy client. It is per
process: fine for one instance, and a shared store (Redis) would be needed to scale out.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Optional

from fastapi import HTTPException, Request

from app.config import get_settings


class SlidingWindowLimiter:
    def __init__(self, budget: int, window_seconds: float = 3600.0, max_keys: int = 10_000):
        self.budget, self.window, self.max_keys = budget, window_seconds, max_keys
        self._hits: dict[str, deque[tuple[float, int]]] = {}

    def check(self, key: str, cost: int = 1, now: Optional[float] = None) -> tuple[bool, int]:
        """Returns (allowed, retry_after_seconds). A rejected request is not counted."""
        if self.budget <= 0:
            return True, 0
        now = time.monotonic() if now is None else now
        q = self._hits.setdefault(key, deque())
        while q and now - q[0][0] >= self.window:
            q.popleft()
        used = sum(c for _, c in q)
        if used + cost > self.budget:
            return False, max(1, int(self.window - (now - q[0][0])) + 1) if q else int(self.window)
        q.append((now, cost))
        if len(self._hits) > self.max_keys:
            self._prune(now)
        return True, 0

    def _prune(self, now: float) -> None:
        for k in [k for k, q in self._hits.items() if not q or now - q[-1][0] >= self.window]:
            del self._hits[k]


limiter = SlidingWindowLimiter(get_settings().rate_limit_per_hour)
daily_limiter = SlidingWindowLimiter(get_settings().daily_budget, window_seconds=86_400)
EVERYONE = "everyone"


def client_key(request: Request) -> str:
    if get_settings().trust_proxy:
        # Render sits behind Cloudflare, which overwrites this header. X-Forwarded-For can start with
        # anything the visitor typed, so it is only the second choice.
        for header in ("cf-connecting-ip", "x-forwarded-for"):
            address = request.headers.get(header, "").split(",")[0].strip()
            if address:
                return address
    return request.client.host if request.client else "unknown"


def charge(request: Request, cost: int) -> None:
    """Counts work that is about to start, or refuses it with a 429. Routes call this only after
    checking the cache, so saved answers stay free and still open when the budget is used up."""
    allowed, retry_after = limiter.check(client_key(request), cost)
    message = f"You have used this hour's allowance. Try again in about {max(1, retry_after // 60)} minute(s)."
    if allowed:
        allowed, retry_after = daily_limiter.check(EVERYONE, cost)
        message = "DevPulse has used up today's free AI quota. Saved results and share links still open."
    if not allowed:
        raise HTTPException(status_code=429, detail=message, headers={"Retry-After": str(retry_after)})
