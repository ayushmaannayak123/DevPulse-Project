from __future__ import annotations

from typing import Optional


def rank_of(ranked_names: list[str], expected: list[str]) -> Optional[int]:
    """1-based rank of the first acceptable repo in the results, or None."""
    wanted = {e.lower() for e in expected}
    for i, name in enumerate(ranked_names, start=1):
        if name.lower() in wanted:
            return i
    return None


def summarize(ranks: list[Optional[int]]) -> dict:
    n = len(ranks)
    if not n:
        return {"cases": 0, "hit@1": 0.0, "hit@3": 0.0, "hit@5": 0.0, "mrr": 0.0}

    def hit(k: int) -> float:
        return round(sum(1 for r in ranks if r is not None and r <= k) / n, 3)

    mrr = round(sum(1 / r for r in ranks if r) / n, 3)
    return {"cases": n, "hit@1": hit(1), "hit@3": hit(3), "hit@5": hit(5), "mrr": mrr}
