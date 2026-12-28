"""Pure ranking helpers for problem-first search. No network, no framework imports,
so every rule here is unit-tested offline."""
from __future__ import annotations

import re
from typing import Any, Optional

from app.services.static_analysis import classify_license, os_mentions

FIT_WEIGHT, QUALITY_WEIGHT = 0.75, 0.25
LOW_RELEVANCE = 3.0
UNVERIFIED_FIT_FACTOR = 0.75
NON_TOOL_KINDS = {"list", "tutorial"}


def clamp10(x: float) -> float:
    return max(0.0, min(10.0, float(x)))


def blend(fit: float, quality: float) -> float:
    """Relevance leads; health refines. A perfect fit that is abandoned still ranks below a
    perfect fit that is maintained, but never below an unrelated healthy repo."""
    return round(FIT_WEIGHT * fit + QUALITY_WEIGHT * quality, 1)


def build_query(q: str, language: Optional[str], min_stars: int) -> str:
    parts = [q]
    if language and "language:" not in q:
        parts.append(f"language:{language}")
    parts += ["archived:false", "fork:false"]
    if min_stars:
        parts.append(f"stars:>={min_stars}")
    return " ".join(parts)


def merge_round_robin(result_lists: list[list[dict]], exclude: set[str], cap: int) -> list[dict]:
    """Interleaves results so every query angle contributes; drops duplicates and excluded repos."""
    seen = set(exclude)
    merged: list[dict] = []
    for i in range(max((len(r) for r in result_lists), default=0)):
        for results in result_lists:
            if i < len(results):
                repo = results[i]
                key = repo["full_name"].lower()
                if key in seen:
                    continue
                seen.add(key)
                merged.append(repo)
                if len(merged) >= cap:
                    return merged
    return merged


def select_finalists(
    pool: list[dict], triage: dict[str, tuple[float, str]], kind_wanted: str, n: int
) -> list[dict]:
    """Picks the repos worth a deep look. Curated lists and tutorials are dropped unless the
    user wants to learn. With no triage data the pool keeps GitHub's own relevance order."""
    scored = []
    for idx, repo in enumerate(pool):
        rel, kind = triage.get(repo["full_name"].lower(), (None, None))
        if kind in NON_TOOL_KINDS and kind_wanted != "learning":
            continue
        scored.append((rel if rel is not None else 2.0, -idx, repo))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    strong = [x for x in scored if x[0] >= LOW_RELEVANCE]
    chosen = strong[:n] if len(strong) >= min(3, n) else scored[:n]
    return [x[2] for x in chosen]


def _canonical_os(s: Optional[str]) -> Optional[str]:
    t = (s or "").lower()
    if "win" in t:
        return "windows"
    if "mac" in t or "osx" in t or "darwin" in t:
        return "macos"
    if "linux" in t or "ubuntu" in t or "debian" in t:
        return "linux"
    return None


def constraint_flags(metadata: Any, constraints: Any, readme_text: str = "") -> tuple[list[str], float]:
    """Deterministic, explainable checks against the user's constraints -> (flags, penalty)."""
    if not constraints:
        return [], 0.0
    flags: list[str] = []
    penalty = 0.0
    lic = classify_license(metadata.license)
    shown = metadata.license or "no license"
    use = constraints.intended_use
    if use == "commercial_closed_source":
        if lic["commercial_closed_source"] == "no":
            flags.append(f"License ({shown}) likely blocks closed-source commercial use")
            penalty += 3.0
        elif lic["commercial_closed_source"] in ("caution", "unknown"):
            flags.append(f"License ({shown}) needs a closer look for closed-source commercial use")
            penalty += 1.0
    elif use == "open_source" and lic["open_source_derivative"] == "no":
        flags.append(f"License ({shown}) gives no clear permission to build on it")
        penalty += 3.0
    elif use == "personal" and lic["personal"] == "caution":
        flags.append("No license: unclear permission even for personal use")
        penalty += 1.0

    if constraints.avoid_gpu:
        text = f"{metadata.description or ''} {' '.join(metadata.topics or [])} {readme_text}"
        if re.search(r"\b(gpu|cuda)\b", text, re.I):
            flags.append("Mentions GPU/CUDA: check whether it is required")
            penalty += 1.0

    want = _canonical_os(constraints.os)
    mentions = os_mentions(readme_text)
    if want and mentions and want not in mentions:
        flags.append(f"README mentions {', '.join(mentions)} but not {want}")
        penalty += 1.0
    return flags, penalty
