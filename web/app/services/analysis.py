from __future__ import annotations

import asyncio
import logging
from typing import Any

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.schemas import (
    ContentSignals,
    DependencyReport,
    LicenseGuide,
    MaintenanceInsights,
    PrivacyReport,
    RepoAnalysisResponse,
    RepoMetadata,
    VulnerableDependency,
)
from app.services.cache import get_cached_analysis, normalize_cache_key, store_analysis
from app.services.github_client import GitHubClient, parse_repo_input
from app.services.insights import fetch_scorecard, recommend, response_stats
from app.services.llm_report import generate_report, llm_configured
from app.services.osv import check_vulnerabilities
from app.services.repo_content import fetch_repo_content
from app.services.repo_fetcher import fetch_repo_bundle
from app.services.scoring import compute_scores
from app.services.setup_analysis import analyze_setup
from app.services.static_analysis import (
    ENV_EXAMPLE_NAMES,
    bus_factor,
    classify_license,
    count_env_vars,
    detect_frameworks,
    detect_telemetry,
    maintenance_forecast,
    mentions_gpu,
    parse_dependencies,
)

logger = logging.getLogger(__name__)


def _maintenance_insights(weekly: Any, totals: Any) -> MaintenanceInsights:
    weekly = weekly if isinstance(weekly, list) else None
    totals = totals if isinstance(totals, list) else None
    bf, share = bus_factor(totals) if totals else (None, None)
    trend, forecast = maintenance_forecast(weekly) if weekly else ("unknown", "Unknown")
    return MaintenanceInsights(
        bus_factor=bf,
        top_contributor_share=share,
        weekly_commits_last_13=sum(weekly[-13:]) if weekly else None,
        trend=trend,
        forecast=forecast,
    )


async def build_deep_context(metadata: RepoMetadata, tree: dict | None = None) -> dict[str, Any]:
    """Reads the repo's real files and derives everything the metadata alone can't tell us.
    Each piece degrades to None on failure instead of failing the whole analysis."""
    ctx: dict[str, Any] = {
        "content": None, "dependencies": None, "privacy": None, "setup": None,
        "license_guide": LicenseGuide(spdx=metadata.license, **classify_license(metadata.license)),
        "maintenance": None, "responsiveness": None, "scorecard": None,
    }
    client = GitHubClient()
    try:
        content_raw, weekly, totals, closed_prs, closed_issues, scorecard = await asyncio.gather(
            fetch_repo_content(client, metadata.owner, metadata.name, metadata.default_branch, tree),
            client.get_commit_activity(metadata.owner, metadata.name),
            client.get_contributor_totals(metadata.owner, metadata.name),
            client.get_recent_closed(metadata.owner, metadata.name, "pulls"),
            client.get_recent_closed(metadata.owner, metadata.name, "issues"),
            fetch_scorecard(metadata.owner, metadata.name),
            return_exceptions=True,
        )
    finally:
        await client.aclose()

    ctx["maintenance"] = _maintenance_insights(weekly, totals)
    if isinstance(closed_prs, list) or isinstance(closed_issues, list):
        ctx["responsiveness"] = response_stats(
            closed_prs if isinstance(closed_prs, list) else [],
            closed_issues if isinstance(closed_issues, list) else [],
        )
    ctx["scorecard"] = scorecard if not isinstance(scorecard, BaseException) else None
    if isinstance(content_raw, Exception):
        logger.warning("Could not read repo content for %s: %r", metadata.full_name, content_raw)
        return ctx

    deps = parse_dependencies(content_raw.files)
    frameworks = detect_frameworks(deps)
    env_count = max(
        (count_env_vars(t) for p, t in content_raw.files.items() if p.split("/")[-1] in ENV_EXAMPLE_NAMES),
        default=0,
    )
    signals = {
        **content_raw.signals,
        "frameworks": frameworks,
        "gpu_mentioned": mentions_gpu(deps, content_raw.readme),
        "env_var_count": env_count,
    }
    ctx["content"] = ContentSignals(**{k: v for k, v in signals.items() if k in ContentSignals.model_fields})
    ctx["privacy"] = PrivacyReport(**detect_telemetry(deps, content_raw.readme))

    async def dependency_report():
        if not deps:
            return None
        osv = await check_vulnerabilities(deps)
        checked = osv["checked"] if osv else 0
        return DependencyReport(
            total=len(deps),
            ecosystems=sorted({d.ecosystem for d in deps}),
            top_dependencies=[d.name for d in deps][:15],
            checked_for_vulnerabilities=checked,
            unchecked_without_version=len(deps) - checked,
            vulnerable=[VulnerableDependency(**v) for v in osv["vulnerable"]] if osv else [],
            osv_available=osv is not None,
        )

    ctx["dependencies"], ctx["setup"] = await asyncio.gather(
        dependency_report(), analyze_setup(content_raw, frameworks)
    )
    return ctx


def _report_context(ctx: dict[str, Any]) -> dict:
    extra: dict[str, Any] = {}
    if ctx["setup"]:
        extra["setup_analysis"] = ctx["setup"].model_dump(exclude={"grounded_in"})
    if ctx["content"]:
        extra["frameworks"] = ctx["content"].frameworks
        extra["file_signals"] = {
            k: getattr(ctx["content"], k)
            for k in ("has_tests", "has_ci", "has_dockerfile", "has_docs_dir", "has_examples")
        }
    if ctx["dependencies"]:
        extra["dependency_vulnerabilities"] = [v.model_dump() for v in ctx["dependencies"].vulnerable]
        extra["dependency_count"] = ctx["dependencies"].total
    if ctx["privacy"]:
        extra["privacy_indicators"] = ctx["privacy"].indicators
    if ctx["maintenance"]:
        extra["maintenance"] = ctx["maintenance"].model_dump()
    extra["license_summary"] = ctx["license_guide"].summary
    return extra


async def run_analysis(
    repo_input: str, session: AsyncSession, force_refresh: bool = False
) -> RepoAnalysisResponse:
    """Full pipeline: cache -> metadata -> file contents -> scores -> narrative -> cache.
    Raises ValueError / GitHub errors / RuntimeError (LLM) for the caller to map to HTTP."""
    owner, name = parse_repo_input(repo_input)
    cache_key = normalize_cache_key(owner, name)

    if not force_refresh:
        cached = await get_cached_analysis(session, cache_key)
        if cached is not None:
            cached.cached = True
            return cached

    metadata, tree = await fetch_repo_bundle(repo_input)
    ctx = await build_deep_context(metadata, tree)
    scores = compute_scores(
        metadata,
        content=ctx["content"],
        deps=ctx["dependencies"],
        privacy=ctx["privacy"],
        setup=ctx["setup"],
        insights=ctx["maintenance"],
    )
    report = await generate_report(metadata, scores, _report_context(ctx))

    vulnerable = len(ctx["dependencies"].vulnerable) if ctx["dependencies"] else 0
    ctx["recommendation"] = recommend(
        scores,
        ctx["maintenance"].forecast if ctx["maintenance"] else "Unknown",
        vulnerable,
        bool(metadata.license),
        scores.setup_complexity.score if scores.setup_complexity else None,
    )
    result = RepoAnalysisResponse(metadata=metadata, scores=scores, report=report, cached=False, **ctx)
    complete = ctx["content"] is not None and (report.ai_written or not llm_configured())
    if complete:  # don't keep a half-finished analysis for 12h
        await store_analysis(session, cache_key, result)
    return result
