from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import async_session_maker, get_session
from app.models.schemas import (
    AlternativesRequest,
    AnalyzeRequest,
    BeginnerGuide,
    CompareRequest,
    CompareResponse,
    RepoAnalysisResponse,
    SearchConstraints,
    SearchRequest,
    SearchResponse,
    ShareRequest,
    ShareResponse,
    SharedView,
)
from app.ratelimit import charge
from app.services.analysis import run_analysis
from app.services.cache import (
    create_share,
    get_cached_analysis,
    get_cached_search,
    get_latest_analysis,
    get_share,
    normalize_cache_key,
    store_search,
)
from app.services.badge import render_badge
from app.services.beginner import generate_beginner_guide
from app.services.export import analysis_to_markdown
from app.services.llm_report import llm_configured
from app.services.github_client import GitHubNotFoundError, GitHubRateLimitError, parse_repo_input
from app.services.repo_fetcher import fetch_repo_metadata
from app.services.search import find_repos
from app.utils import search_cache_key

logger = logging.getLogger(__name__)
router = APIRouter()

SEARCH_TAG = "1 · Problem-first search (start here)"
ANALYSIS_TAG = "2 · Deep repo analysis"


@contextmanager
def github_errors(label: str):
    """Maps domain errors to HTTP errors consistently across endpoints."""
    try:
        yield
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except GitHubNotFoundError:
        raise HTTPException(status_code=404, detail=f"Repository '{label}' not found")
    except GitHubRateLimitError as e:
        raise HTTPException(status_code=429, detail=str(e))
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.warning("GitHub returned %s for %s", status, label)
        hint = {401: "GitHub rejected the token. Check GITHUB_TOKEN.",
                403: "GitHub refused the request (token lacks access, or a secondary rate limit). Try again shortly."}
        raise HTTPException(status_code=502, detail=hint.get(status, f"GitHub returned an error ({status}). Try again shortly."))
    except httpx.RequestError:
        logger.warning("Could not reach GitHub for %s", label)
        raise HTTPException(status_code=502, detail="Could not reach GitHub. Try again shortly.")
    except RuntimeError:
        logger.exception("LLM step failed for %s", label)
        raise HTTPException(status_code=502, detail="The AI provider call failed. Check LLM_PROVIDER / keys and retry.")


@router.post(
    "/search",
    response_model=SearchResponse,
    tags=[SEARCH_TAG],
    summary="Describe your problem, get ranked repos",
)
async def search_repos(
    request: SearchRequest, http: Request, session: AsyncSession = Depends(get_session)
) -> SearchResponse:
    """Describe a problem in plain language (optionally with constraints like language,
    OS, 'no GPU', or intended license use) and get back ranked, scored repositories with
    a reason each one fits."""
    constraints = request.constraints.model_dump(exclude_none=True) if request.constraints else None
    key = search_cache_key(request.query, request.limit, constraints, [])
    if not request.force_refresh:
        hit = await get_cached_search(session, key)
        if hit is not None:
            hit.cached = True
            return hit
    charge(http, 5)
    with github_errors(request.query):
        result = await find_repos(request.query, request.limit, session, request.constraints)
    if result.results and not result.degraded:  # never cache a degraded or empty answer
        await store_search(session, key, result)
    return result


@router.post(
    "/alternatives",
    response_model=SearchResponse,
    tags=[SEARCH_TAG],
    summary="Find alternatives to a repo",
)
async def alternatives(
    request: AlternativesRequest, http: Request, session: AsyncSession = Depends(get_session)
) -> SearchResponse:
    """Uses the repo's own description and topics as the 'problem', then runs the same
    problem-first search, excluding the repo itself."""
    with github_errors(request.repo):
        owner, name = parse_repo_input(request.repo)
        target = f"{owner}/{name}".lower()
        key = search_cache_key(f"alternatives to {target}", request.limit, None, [target])
        hit = await get_cached_search(session, key)
        if hit is not None:
            hit.cached = True
            return hit
        charge(http, 5)
        meta = await fetch_repo_metadata(request.repo)
        problem = (
            f"Alternatives to {meta.full_name}: {meta.description or 'no description'}. "
            f"Topics: {', '.join(meta.topics[:6]) or 'n/a'}"
        )
        result = await find_repos(problem, request.limit, session, exclude={meta.full_name})
    if result.results and not result.degraded:
        await store_search(session, key, result)
    return result


@router.post(
    "/analyze",
    response_model=RepoAnalysisResponse,
    tags=[ANALYSIS_TAG],
    summary="Deep analysis of one repo",
)
async def analyze_repo(
    request: AnalyzeRequest, http: Request, session: AsyncSession = Depends(get_session)
) -> RepoAnalysisResponse:
    """Reads the repo's real files (README, manifests, file tree) to produce scores,
    a setup walkthrough, dependency vulnerabilities, privacy indicators, a license guide
    and a maintenance forecast."""
    return await _analysis(request, http, session, cost=3)


async def _analysis(request: AnalyzeRequest, http: Request, session: AsyncSession, cost: int) -> RepoAnalysisResponse:
    """The saved analysis if there is a fresh one (free), otherwise a new one."""
    with github_errors(request.repo):
        key = normalize_cache_key(*parse_repo_input(request.repo))
        if not request.force_refresh:
            hit = await get_cached_analysis(session, key)
            if hit is not None:
                hit.cached = True
                return hit
        charge(http, cost)
        return await run_analysis(request.repo, session, force_refresh=True)


_COMPARE_CATEGORIES = {
    "overall": lambda r: r.scores.overall,
    "popularity": lambda r: r.scores.popularity.score,
    "documentation": lambda r: r.scores.documentation.score,
    "maintenance": lambda r: r.scores.maintenance.score,
    "security": lambda r: r.scores.security.score,
    "easiest_setup": lambda r: r.scores.setup_complexity.score if r.scores.setup_complexity else None,
    "best_privacy": lambda r: r.scores.privacy.score if r.scores.privacy else None,
    "most_deployable": lambda r: r.scores.deployment_readiness.score if r.scores.deployment_readiness else None,
}


@router.post(
    "/compare",
    response_model=CompareResponse,
    tags=[ANALYSIS_TAG],
    summary="Compare 2-4 repos side by side",
)
async def compare_repos(
    request: CompareRequest, http: Request, session: AsyncSession = Depends(get_session)
) -> CompareResponse:
    charge(http, 4)

    async def analyze_isolated(repo: str) -> RepoAnalysisResponse:
        async with async_session_maker() as own_session:
            return await run_analysis(repo, own_session)

    outcomes = await asyncio.gather(*[analyze_isolated(r) for r in request.repos], return_exceptions=True)
    results: list[RepoAnalysisResponse] = []
    for repo, outcome in zip(request.repos, outcomes):
        if isinstance(outcome, BaseException):
            with github_errors(repo):
                raise outcome
        results.append(outcome)

    best_for: dict[str, str] = {}
    for category, getter in _COMPARE_CATEGORIES.items():
        scored = [(getter(r), r.metadata.full_name) for r in results if getter(r) is not None]
        if scored:
            best_for[category] = max(scored)[1]
    return CompareResponse(repos=results, best_for=best_for, overall_winner=best_for["overall"])


@router.post("/beginner", response_model=BeginnerGuide, tags=[ANALYSIS_TAG], summary="Explain a repo for beginners")
async def beginner_guide(
    request: AnalyzeRequest, http: Request, session: AsyncSession = Depends(get_session)
) -> BeginnerGuide:
    """Plain-language walkthrough: what it does, what to learn first, step-by-step setup, common mistakes."""
    if not llm_configured():
        raise HTTPException(status_code=400, detail="Beginner mode needs an LLM provider configured in .env.")
    charge(http, 3)
    with github_errors(request.repo):
        analysis = await run_analysis(request.repo, session, request.force_refresh)
        return await generate_beginner_guide(analysis)


@router.post("/export", response_class=PlainTextResponse, tags=[ANALYSIS_TAG], summary="Download a repo report as Markdown")
async def export_report(
    request: AnalyzeRequest, http: Request, session: AsyncSession = Depends(get_session)
) -> PlainTextResponse:
    analysis = await _analysis(request, http, session, cost=3)
    filename = analysis.metadata.full_name.replace("/", "-") + "-report.md"
    return PlainTextResponse(
        analysis_to_markdown(analysis),
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/share", response_model=ShareResponse, tags=[ANALYSIS_TAG], summary="Create a public link to a result")
async def share_result(request: ShareRequest, http: Request, session: AsyncSession = Depends(get_session)) -> ShareResponse:
    """Freezes a result the server already holds (nothing client-supplied is stored) behind a short link."""
    charge(http, 1)
    if request.kind == "search":
        if not request.query:
            raise HTTPException(status_code=400, detail="query is required to share a search")
        constraints = request.constraints.model_dump(exclude_none=True) if request.constraints else None
        hit = await get_cached_search(session, search_cache_key(request.query, request.limit, constraints, []))
        if hit is None:
            raise HTTPException(status_code=404, detail="That search is no longer cached. Run it again, then share.")
        payload = hit.model_dump_json()
    else:
        if not request.repo:
            raise HTTPException(status_code=400, detail="repo is required to share an analysis")
        with github_errors(request.repo):
            owner, name = parse_repo_input(request.repo)
        cached = await get_cached_analysis(session, normalize_cache_key(owner, name))
        if cached is None:
            raise HTTPException(status_code=404, detail="Analyze that repo first, then share.")
        payload = cached.model_dump_json()
    share_id = await create_share(session, request.kind, payload)
    return ShareResponse(id=share_id, path=f"/#s={share_id}")


@router.get("/shared/{share_id}", response_model=SharedView, tags=[ANALYSIS_TAG], summary="Open a shared result")
async def shared_view(share_id: str, session: AsyncSession = Depends(get_session)) -> SharedView:
    row = await get_share(session, share_id) if 4 <= len(share_id) <= 16 else None
    if row is None:
        raise HTTPException(status_code=404, detail="This link does not exist.")
    body = {"kind": row.kind, "created_at": row.created_at.isoformat()}
    if row.kind == "search":
        body["search"] = SearchResponse.model_validate_json(row.payload_json)
    else:
        body["analysis"] = RepoAnalysisResponse.model_validate_json(row.payload_json)
    return SharedView(**body)


@router.get("/badge/{owner}/{name}.svg", tags=[ANALYSIS_TAG], summary="README badge with the overall score")
async def badge(owner: str, name: str, session: AsyncSession = Depends(get_session)) -> Response:
    """Shows the last saved score. It never starts an analysis, so a popular README cannot use up the AI quota."""
    try:
        key = normalize_cache_key(*parse_repo_input(f"{owner}/{name}"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    analysis = await get_latest_analysis(session, key)
    return Response(render_badge(analysis.scores.overall if analysis else None), media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=3600"})
