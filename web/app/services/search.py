"""
Problem-first search, built for accuracy over speed.

  1. Understand   LLM restates the need, picks what KIND of thing is wanted, writes varied queries
  2. Recall       several keyword queries + a stars-sorted pass + topic queries -> pool of ~30 repos
  3. Screen       one LLM call rates every candidate's relevance from its description/topics
                  and drops curated lists / tutorials unless the user wants to learn
  4. Read         finalists get real metadata, quality scores AND their README opening
  5. Judge        LLM scores fit from that evidence and must quote a phrase from the repo's own
                  text; the quote is checked against the text, and unverifiable claims are marked down
  6. Rank         fit leads (75%), health refines (25%); constraint conflicts subtract

Every LLM step degrades to a clearly-labelled fallback instead of failing silently.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.schemas import (
    RepoMetadata,
    ScoreBreakdown,
    SearchConstraints,
    SearchResponse,
    SearchResultItem,
)
from app.services.cache import get_cached_many, normalize_cache_key
from app.services.github_client import GitHubClient, GitHubRateLimitError
from app.services.llm_report import call_llm_json, llm_configured
from app.services.ranking import (
    LOW_RELEVANCE,
    UNVERIFIED_FIT_FACTOR,
    blend,
    build_query,
    clamp10,
    constraint_flags,
    merge_round_robin,
    select_finalists,
)
from app.services.repo_fetcher import fetch_repo_bundle
from app.services.scoring import compute_scores
from app.services.static_analysis import (
    evidence_in_corpus,
    mentions_gpu,
    os_mentions,
    readme_excerpt,
)

logger = logging.getLogger(__name__)

POOL_SIZE = 30
PER_QUERY = 15
MAX_FINALISTS = 8
MIN_STARS = 10  # first pass ignores near-empty repos; relaxed automatically if that finds too few
FETCH_CONCURRENCY = 4
README_CHARS = 15_000
# Warnings starting with these mean the answer is degraded or partial, so it is never cached.
DEGRADED_PREFIXES = ("No LLM", "Couldn't", "Partial")

INTENT_SYSTEM = """You turn a developer's problem into a precise search plan for GitHub. \
Return ONLY a JSON object, no markdown:

{"core_need": "one sentence restating what they need",
 "kind_wanted": "library | framework | app | tool | dataset | learning | any",
 "queries": ["...", "...", "..."],
 "topics": ["..."],
 "too_vague": false,
 "clarifying_question": ""}

Rules:
- queries: 3 to 4, each 2-4 SHORT keywords. GitHub requires every word to match, so long queries \
return nothing. Cover different angles: the generic term, a more specific term, the jargon or \
synonyms projects actually use in their descriptions, and the underlying technique.
- topics: 0 to 3 lowercase GitHub topic names you are confident exist (like "ocr", "web-scraping"). \
Leave empty when unsure.
- Do not add language:, stars: or other qualifiers. The app adds them.
- too_vague is true only when the request cannot be searched meaningfully (like "something cool"). \
Then ask ONE short clarifying_question.
- Never invent repository names."""

TRIAGE_SYSTEM = """You screen GitHub search results for relevance to a developer's need. Judge ONLY \
from the data given; assume nothing a description or topics don't show. For each candidate return:
- rel: 0-10 (9-10 built for exactly this need; 6-8 clearly useful for it; 3-5 related but not \
meant for it; 0-2 unrelated or merely mentions the topic)
- kind: library | framework | app | tool | list | tutorial | other  (list = curated "awesome" \
lists; tutorial = courses, examples, demos, homework, interview prep)
Return ONLY JSON: {"items":[{"n":"owner/name","rel":0,"kind":"library"}]} with every candidate \
exactly once, n exactly as given."""

JUDGE_SYSTEM = """You pick the right open-source repository for a developer's need. For each \
candidate you get its description, topics, a README excerpt, quality scores (0-10) and detected \
signals. Judge how well it solves THE STATED NEED, not its general quality.

fit scale: 9-10 purpose-built for exactly this; 6-8 solves it, maybe with adaptation; 3-5 related \
but not purpose-built; 0-2 unrelated or only mentions the topic. Lower the fit when the repo's kind \
does not match kind_wanted, or when it conflicts with a constraint (language, OS, GPU, license use).

Rules:
- Use ONLY the provided data. Never invent features.
- evidence: a phrase of at most 15 words copied EXACTLY, character for character, from that \
candidate's description, topics or readme_excerpt, which supports your fit score. If nothing in \
the text supports it, use "" and set confidence to "low".
- confidence: high | medium | low.
- why_it_fits: 1-2 plain sentences. caveat: one short sentence on the biggest risk or mismatch, or "".

Return ONLY JSON: {"results":[{"full_name":"owner/name","fit":0,"confidence":"high","evidence":"...",\
"why_it_fits":"...","caveat":""}]} with every candidate exactly once, full_name exactly as given."""


def _constraints_text(c: Optional[SearchConstraints]) -> str:
    if not c:
        return ""
    parts = []
    if c.language:
        parts.append(f"language: {c.language}")
    if c.os:
        parts.append(f"must run on: {c.os}")
    if c.avoid_gpu:
        parts.append("must NOT require a GPU")
    if c.intended_use:
        parts.append(f"intended use: {c.intended_use.replace('_', ' ')}")
    if c.notes:
        parts.append(c.notes)
    return "; ".join(parts)


def _compact(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), default=str)


# ------------------------------------------------------------------ 1. understand
async def _understand(
    problem: str, constraints: Optional[SearchConstraints], warnings: list[str]
) -> dict[str, Any]:
    fallback: dict[str, Any] = {
        "core_need": problem, "kind_wanted": "any", "queries": [problem],
        "topics": [], "too_vague": False, "clarifying_question": "",
    }
    if not llm_configured():
        warnings.append("No LLM configured: searched GitHub with your raw text and could not judge relevance.")
        return fallback
    user = f"Problem: {problem}"
    if _constraints_text(constraints):
        user += f"\nConstraints: {_constraints_text(constraints)}"
    try:
        data = await call_llm_json(INTENT_SYSTEM, user)
    except Exception:
        logger.exception("Intent analysis failed")
        warnings.append("Couldn't analyze your request with the LLM: searched with your raw text instead.")
        return fallback

    queries = []
    for q in data.get("queries") or []:
        if isinstance(q, str):
            cleaned = " ".join(w for w in q.split() if ":" not in w)[:60].strip()
            if cleaned and cleaned.lower() not in {x.lower() for x in queries}:
                queries.append(cleaned)
    topics = [
        t.strip().lower() for t in (data.get("topics") or [])
        if isinstance(t, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", t.strip().lower())
    ]
    kind = str(data.get("kind_wanted", "any")).lower()
    return {
        "core_need": str(data.get("core_need") or problem),
        "kind_wanted": kind if kind in {"library", "framework", "app", "tool", "dataset", "learning", "any"} else "any",
        "queries": queries[:4] or [problem],
        "topics": topics[:3],
        "too_vague": bool(data.get("too_vague")),
        "clarifying_question": str(data.get("clarifying_question") or "").strip(),
    }


# ------------------------------------------------------------------ 2. recall
async def _collect_pool(
    intent: dict[str, Any], constraints: Optional[SearchConstraints], exclude: set[str], limit: int
) -> tuple[list[dict], list[str]]:
    language = constraints.language if constraints else None
    queries: list[str] = intent["queries"]
    jobs: list[tuple[str, Optional[str]]] = [(q, None) for q in queries]
    jobs.append((queries[0], "stars"))  # surfaces the well-known answers best-match can bury
    jobs += [(f"topic:{t}", None) for t in intent["topics"][:2]]

    warnings: list[str] = []
    client = GitHubClient()
    try:
        merged: list[dict] = []
        for min_stars in (MIN_STARS, 0):
            outcomes = await asyncio.gather(
                *[
                    client.search_repositories(build_query(q, language, min_stars), per_page=PER_QUERY, sort=sort)
                    for q, sort in jobs
                ],
                return_exceptions=True,
            )
            lists = [o for o in outcomes if isinstance(o, list)]
            errors = [o for o in outcomes if isinstance(o, BaseException)]
            if not lists:
                rate = next((e for e in errors if isinstance(e, GitHubRateLimitError)), None)
                if rate:
                    raise rate
                logger.warning("All GitHub searches failed: %r", errors[:1])
                return [], ["Couldn't reach GitHub search. Try again in a minute."]
            if errors:
                warnings.append("Partial: some search queries failed, so coverage may be lower.")
            merged = merge_round_robin(lists, exclude, POOL_SIZE)
            if len(merged) >= max(limit, 5):
                break  # enough candidates; otherwise retry once without the stars floor
        return merged, warnings
    finally:
        await client.aclose()


# ------------------------------------------------------------------ 3. screen
async def _triage(
    problem: str, intent: dict[str, Any], pool: list[dict], warnings: list[str]
) -> dict[str, tuple[float, str]]:
    if not llm_configured():
        return {}
    payload = {
        "problem": problem,
        "need": intent["core_need"],
        "kind_wanted": intent["kind_wanted"],
        "candidates": [
            {
                "n": r["full_name"],
                "d": (r.get("description") or "")[:160],
                "t": (r.get("topics") or [])[:6],
                "l": r.get("language"),
                "s": r.get("stargazers_count", 0),
                "y": (r.get("pushed_at") or "")[:4],
            }
            for r in pool
        ],
    }
    try:
        data = await call_llm_json(TRIAGE_SYSTEM, _compact(payload))
    except Exception:
        logger.exception("Triage failed")
        warnings.append("Couldn't screen candidates for relevance: kept GitHub's own ordering.")
        return {}
    out: dict[str, tuple[float, str]] = {}
    for item in data.get("items") or []:
        try:
            out[str(item["n"]).lower()] = (clamp10(item["rel"]), str(item.get("kind", "other")).lower())
        except (KeyError, TypeError, ValueError):
            continue
    return out


# ------------------------------------------------------------------ 4. read
async def _load_finalists(
    names: list[str], session: AsyncSession, warnings: list[str]
) -> list[tuple[RepoMetadata, ScoreBreakdown, str]]:
    """Metadata + quality scores (cached analyses reused) + README text for each finalist."""
    keys = {n: normalize_cache_key(*n.split("/", 1)) for n in names}
    cached = await get_cached_many(session, list(keys.values()))
    sem = asyncio.Semaphore(FETCH_CONCURRENCY)
    client = GitHubClient()

    async def load(name: str):
        owner, repo = name.split("/", 1)
        async with sem:
            hit = cached.get(keys[name])
            if hit is not None:
                readme = await client.get_readme_text(owner, repo, README_CHARS)
                return hit.metadata, hit.scores, readme
            (metadata, _tree), readme = await asyncio.gather(
                fetch_repo_bundle(name), client.get_readme_text(owner, repo, README_CHARS)
            )
            return metadata, compute_scores(metadata), readme

    try:
        outcomes = await asyncio.gather(*[load(n) for n in names], return_exceptions=True)
    finally:
        await client.aclose()

    loaded, failed = [], 0
    for name, outcome in zip(names, outcomes):
        if isinstance(outcome, BaseException):
            logger.warning("Skipping %s: %r", name, outcome)
            failed += 1
        else:
            loaded.append(outcome)
    if not loaded and failed:
        first = next(o for o in outcomes if isinstance(o, BaseException))
        if isinstance(first, GitHubRateLimitError):
            raise first
    if failed:
        warnings.append(f"Partial: {failed} candidate(s) could not be analyzed and were skipped.")
    return loaded


# ------------------------------------------------------------------ 5. judge
def _corpus(meta: RepoMetadata, readme: str) -> str:
    """Exactly the text the judge is shown, so evidence can be verified against it."""
    return f"{meta.description or ''} {' '.join(meta.topics)} {readme_excerpt(readme)}"


async def _judge(
    problem: str,
    intent: dict[str, Any],
    constraints: Optional[SearchConstraints],
    loaded: list[tuple[RepoMetadata, ScoreBreakdown, str]],
    warnings: list[str],
) -> dict[str, dict[str, Any]]:
    if not llm_configured() or not loaded:
        return {}
    candidates = [
        {
            "full_name": m.full_name,
            "description": m.description,
            "topics": m.topics[:8],
            "language": m.primary_language,
            "license": m.license,
            "stars": m.stars,
            "last_push": m.pushed_at.date().isoformat() if m.pushed_at else None,
            "quality": {
                "overall": s.overall,
                "maintenance": s.maintenance.score,
                "documentation": s.documentation.score,
            },
            "readme_excerpt": readme_excerpt(readme),
            "signals": {"gpu_mentioned": mentions_gpu([], readme), "os_mentioned": os_mentions(readme)},
        }
        for m, s, readme in loaded
    ]
    payload = {
        "problem": problem,
        "core_need": intent["core_need"],
        "kind_wanted": intent["kind_wanted"],
        "constraints": constraints.model_dump(exclude_none=True) if constraints else None,
        "candidates": candidates,
    }
    try:
        data = await call_llm_json(JUDGE_SYSTEM, _compact(payload))
    except Exception:
        logger.exception("Fit judging failed")
        warnings.append("Couldn't judge fit in detail: ranked on the quick relevance screen only.")
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in data.get("results") or []:
        try:
            out[str(item["full_name"]).lower()] = {
                "fit": clamp10(item["fit"]),
                "confidence": str(item.get("confidence", "low")).lower(),
                "evidence": str(item.get("evidence") or "").strip(),
                "why": str(item.get("why_it_fits") or "").strip(),
                "caveat": str(item.get("caveat") or "").strip(),
            }
        except (KeyError, TypeError, ValueError):
            continue
    return out


# ------------------------------------------------------------------ 6. rank
def _build_items(
    loaded: list[tuple[RepoMetadata, ScoreBreakdown, str]],
    judged: dict[str, dict[str, Any]],
    triage: dict[str, tuple[float, str]],
    constraints: Optional[SearchConstraints],
    pool_index: dict[str, int],
) -> list[tuple[tuple, SearchResultItem]]:
    built = []
    for meta, scores, readme in loaded:
        key = meta.full_name.lower()
        flags, penalty = constraint_flags(meta, constraints, readme)
        j, tri = judged.get(key), triage.get(key)
        fit: Optional[float] = None
        confidence = evidence = None
        verified: Optional[bool] = None
        why = meta.description or "No description provided."
        if j:
            fit, confidence = j["fit"], j["confidence"]
            evidence = j["evidence"] or None
            verified = bool(evidence) and evidence_in_corpus(evidence, _corpus(meta, readme))
            if not verified:
                fit = round(fit * UNVERIFIED_FIT_FACTOR, 1)
                flags.append("Fit claim could not be verified against the repo's own text")
            if j["why"]:
                why = j["why"] + (f" Caveat: {j['caveat']}" if j["caveat"] else "")
        elif tri:
            fit = tri[0]
            flags.append("Ranked on a quick relevance screen only")
        final = max(0.0, round((blend(fit, scores.overall) if fit is not None else scores.overall) - penalty, 1))
        item = SearchResultItem(
            rank=0, metadata=meta, scores=scores,
            fit_score=None if fit is None else round(fit, 1),
            final_score=final, why_it_fits=why, constraint_flags=flags,
            confidence=confidence, evidence=evidence, evidence_verified=verified,
        )
        # judged repos first, best final score first; unjudged keep GitHub's own relevance order
        sort_key = (0, -final) if fit is not None else (1, pool_index.get(key, 999))
        built.append((sort_key, item))
    built.sort(key=lambda x: x[0])
    return built


async def find_repos(
    problem: str,
    limit: int,
    session: AsyncSession,
    constraints: Optional[SearchConstraints] = None,
    exclude: Optional[set[str]] = None,
) -> SearchResponse:
    warnings: list[str] = []
    intent = await _understand(problem, constraints, warnings)
    base = dict(
        query=problem,
        understood_as=intent["core_need"],
        clarifying_question=intent["clarifying_question"] if intent["too_vague"] else "",
    )

    pool, pool_warnings = await _collect_pool(intent, constraints, {e.lower() for e in (exclude or set())}, limit)
    warnings += pool_warnings
    searched = intent["queries"]
    if not pool:
        return SearchResponse(
            **base, search_queries_used=searched, results=[], warnings=warnings,
            top_pick_summary="No matching repositories found. Try describing the problem differently.",
            degraded=any(w.startswith(DEGRADED_PREFIXES) for w in warnings),
        )

    triage = await _triage(problem, intent, pool, warnings)
    finalists = select_finalists(pool, triage, intent["kind_wanted"], min(limit + 2, MAX_FINALISTS))
    loaded = await _load_finalists([r["full_name"] for r in finalists], session, warnings)
    judged = await _judge(problem, intent, constraints, loaded, warnings)

    pool_index = {r["full_name"].lower(): i for i, r in enumerate(pool)}
    items = [it for _, it in _build_items(loaded, judged, triage, constraints, pool_index)]

    # hide clear mismatches, but never return an empty page just because everything is weak
    visible = [it for it in items if it.fit_score is None or it.fit_score >= LOW_RELEVANCE]
    hidden = 0
    if visible:
        hidden, items = len(items) - len(visible), visible
    elif items:
        warnings.append("No strong matches were found; showing the closest candidates.")
    items = items[:limit]
    for i, it in enumerate(items, start=1):
        it.rank = i

    summary = ""
    if items and items[0].fit_score is not None:
        top = items[0]
        summary = (
            f"Start with {top.metadata.full_name}. {top.why_it_fits}"
            if top.fit_score >= 5
            else f"No strong match found. Closest: {top.metadata.full_name}. {top.why_it_fits}"
        )

    degraded = any(w.startswith(DEGRADED_PREFIXES) for w in warnings)
    if constraints and _constraints_text(constraints):
        warnings.append(f"Applied your constraints: {_constraints_text(constraints)}")
    return SearchResponse(
        **base,
        search_queries_used=searched,
        top_pick_summary=summary,
        results=items,
        warnings=warnings,
        degraded=degraded,
        pool_size=len(pool),
        analyzed=len(loaded),
        hidden_low_relevance=hidden,
    )
