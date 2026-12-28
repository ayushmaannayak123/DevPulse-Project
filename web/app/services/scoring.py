from __future__ import annotations

import math
from datetime import datetime, timezone

from typing import Optional

from app.models.schemas import (
    CategoryScore,
    ContentSignals,
    DependencyReport,
    MaintenanceInsights,
    PrivacyReport,
    RepoMetadata,
    ScoreBreakdown,
    SetupAnalysis,
)


def _clamp(value: float, low: float = 0.0, high: float = 10.0) -> float:
    return max(low, min(high, value))


def _log_scale(value: int, ceiling: int) -> float:
    """Maps 0..ceiling onto a 0..10 scale using a log curve, so early stars/forks
    count for more than the marginal star at 50k (diminishing returns)."""
    if value <= 0:
        return 0.0
    return _clamp(10 * math.log10(value + 1) / math.log10(ceiling + 1))


def _days_since(dt: datetime | None) -> float | None:
    if dt is None:
        return None
    now = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (now - dt).days


def score_popularity(m: RepoMetadata) -> CategoryScore:
    star_score = _log_scale(m.stars, ceiling=100_000)
    fork_score = _log_scale(m.forks, ceiling=20_000)
    contributor_score = _log_scale(m.contributors_count or 0, ceiling=1_000)

    weighted = star_score * 0.5 + fork_score * 0.25 + contributor_score * 0.25
    reasons = [
        f"{m.stars:,} stars",
        f"{m.forks:,} forks",
    ]
    if m.contributors_count is not None:
        reasons.append(f"{m.contributors_count:,} contributors")
    return CategoryScore(name="Popularity", score=round(weighted, 1), reasons=reasons)


def score_documentation(m: RepoMetadata) -> CategoryScore:
    score = 0.0
    reasons = []

    if m.readme_length_chars:
        # a substantial README (roughly 2000+ bytes) suggests real documentation,
        # not just a one-line description
        readme_pts = _clamp(4 * min(1.0, m.readme_length_chars / 2000))
        score += readme_pts
        reasons.append(f"README is {m.readme_length_chars:,} bytes")
    else:
        reasons.append("No README detected")

    if m.has_wiki:
        score += 2
        reasons.append("Wiki enabled")
    if m.has_contributing_guide:
        score += 2
        reasons.append("Has CONTRIBUTING guide")
    if m.homepage:
        score += 1
        reasons.append("Has a documentation/homepage link")
    if m.topics:
        score += 1
        reasons.append(f"Tagged with {len(m.topics)} topics")

    return CategoryScore(name="Documentation", score=round(_clamp(score), 1), reasons=reasons)


def score_maintenance(m: RepoMetadata, insights: Optional[MaintenanceInsights] = None) -> CategoryScore:
    reasons = []

    if m.is_archived:
        reasons.append("Repository is archived (no longer maintained)")
        return CategoryScore(name="Maintenance", score=0.5, reasons=reasons)

    days_since_push = _days_since(m.pushed_at)
    if days_since_push is not None:
        if days_since_push <= 30:
            recency_score = 5.0
            reasons.append("Pushed to within the last 30 days")
        elif days_since_push <= 180:
            recency_score = 3.5
            reasons.append(f"Last push {days_since_push} days ago")
        elif days_since_push <= 365:
            recency_score = 2.0
            reasons.append(f"Last push {days_since_push} days ago (slowing down)")
        else:
            recency_score = 0.5
            reasons.append(f"No push in {days_since_push} days")
    else:
        recency_score = 0.0

    release_score = 0.0
    if m.release_count:
        release_score = _clamp(2 * min(1.0, m.release_count / 10))
        reasons.append(f"{m.release_count} releases published")
    else:
        reasons.append("No formal releases")

    issue_score = 0.0
    total_issues = (m.open_issues_count or 0) + (m.closed_issues_count or 0)
    if total_issues > 0:
        close_ratio = (m.closed_issues_count or 0) / total_issues
        issue_score = _clamp(3 * close_ratio)
        reasons.append(f"{round(close_ratio * 100)}% of issues closed")

    total = recency_score + release_score + issue_score

    if insights:
        if insights.bus_factor == 1 and insights.top_contributor_share:
            total -= 1.0
            reasons.append(
                f"Bus factor of 1: one person wrote {round(insights.top_contributor_share * 100)}% of commits"
            )
        elif insights.bus_factor and insights.bus_factor >= 3:
            reasons.append(f"Healthy bus factor ({insights.bus_factor} people cover half of all commits)")
        if insights.forecast in ("At Risk", "Abandoned"):
            total -= 1.5
            reasons.append(f"Commit activity forecast: {insights.forecast}")
        elif insights.forecast in ("Very Active", "Stable"):
            reasons.append(f"Commit activity forecast: {insights.forecast}")
    total = _clamp(total)
    return CategoryScore(name="Maintenance", score=round(total, 1), reasons=reasons)


def score_security(
    m: RepoMetadata,
    deps: Optional[DependencyReport] = None,
    content: Optional[ContentSignals] = None,
) -> CategoryScore:
    score = 0.0
    reasons = []

    if m.has_security_policy:
        score += 3
        reasons.append("Has a SECURITY.md policy")
    else:
        reasons.append("No SECURITY.md policy found")

    if m.has_ci_workflows:
        score += 3
        reasons.append("Has CI/CD workflows (automated checks on changes)")
    else:
        reasons.append("No CI/CD workflows detected")

    if m.license:
        score += 2
        reasons.append(f"Licensed under {m.license}")
    else:
        reasons.append("No license detected — legal risk for adoption")

    if m.is_archived:
        score -= 4
        reasons.append("Archived repos receive no security patches")

    days_since_push = _days_since(m.pushed_at)
    if days_since_push is not None and days_since_push <= 180:
        score += 2
    elif days_since_push is not None and days_since_push > 730:
        reasons.append("Stale codebase — unpatched vulnerabilities are more likely")

    if deps and deps.osv_available and deps.checked_for_vulnerabilities:
        if deps.vulnerable:
            score -= min(3.0, 0.75 * len(deps.vulnerable))
            reasons.append(
                f"{len(deps.vulnerable)} of {deps.checked_for_vulnerabilities} checked dependencies have known vulnerabilities (OSV)"
            )
        else:
            reasons.append(f"No known vulnerabilities in {deps.checked_for_vulnerabilities} checked dependencies (OSV)")
    elif deps and not deps.osv_available:
        reasons.append("Dependency vulnerability check unavailable (OSV unreachable)")
    if content:
        if content.binary_files:
            score -= 1.0
            reasons.append(f"Contains committed binaries (e.g. {content.binary_files[0]}) — harder to audit")
        if content.install_scripts:
            reasons.append(f"Ships install scripts ({content.install_scripts[0]}) — read before running")
        if content.has_codeowners:
            score += 0.5
            reasons.append("Has CODEOWNERS (review ownership defined)")

    return CategoryScore(name="Security", score=round(_clamp(score), 1), reasons=reasons)


def score_setup_complexity(
    setup: Optional[SetupAnalysis], content: Optional[ContentSignals]
) -> Optional[CategoryScore]:
    """10 = very easy to set up, 0 = painful."""
    if setup is None and content is None:
        return None
    reasons: list[str] = []
    base = {"easy": 9.0, "moderate": 6.0, "hard": 3.0}.get(setup.difficulty if setup else "", 5.0)
    if setup:
        reasons.append(f"Setup difficulty judged {setup.difficulty} from the README/config")
        if setup.estimated_minutes:
            reasons.append(f"Roughly {setup.estimated_minutes} minutes")
        if len(setup.external_services) > 0:
            base -= min(1.5, 0.5 * len(setup.external_services))
            reasons.append(f"Needs external services: {', '.join(setup.external_services[:3])}")
    if content:
        if content.has_dockerfile or content.has_compose:
            base += 1.0
            reasons.append("Docker support simplifies setup")
        if setup and setup.gpu_required or content.gpu_mentioned:
            base -= 1.0
            reasons.append("May require a GPU / CUDA")
        if content.env_var_count > 5:
            base -= 0.5
            reasons.append(f"{content.env_var_count} environment variables to configure")
    return CategoryScore(name="Setup Complexity (10 = easy)", score=round(_clamp(base), 1), reasons=reasons)


def score_project_quality(m: RepoMetadata, content: Optional[ContentSignals]) -> Optional[CategoryScore]:
    if content is None:
        return None
    score, reasons = 0.0, []
    checks = [
        (content.has_tests, 3.0, "Has a test suite", "No tests detected"),
        (content.has_ci or m.has_ci_workflows, 2.0, "Has CI", "No CI detected"),
        (bool(m.license), 1.0, "Has a license", "No license"),
        (content.has_issue_templates, 1.0, "Has issue templates", "No issue templates"),
        (content.has_examples, 1.0, "Has examples", "No examples folder"),
        (content.has_docs_dir, 1.0, "Has a docs folder", "No docs folder"),
        (content.has_lockfile, 0.5, "Has a lockfile (reproducible installs)", "No lockfile"),
        (content.has_changelog, 0.5, "Has a changelog", "No changelog"),
    ]
    for ok, pts, yes, no in checks:
        if ok:
            score += pts
        reasons.append(yes if ok else no)
    return CategoryScore(name="Project Quality", score=round(_clamp(score), 1), reasons=reasons)


def score_privacy(privacy: Optional[PrivacyReport]) -> Optional[CategoryScore]:
    if privacy is None:
        return None
    if not privacy.indicators:
        return CategoryScore(
            name="Privacy", score=9.0,
            reasons=["No telemetry/analytics indicators found in dependencies or README (heuristic)"],
        )
    score = 10.0 - min(6.0, 2.0 * len(privacy.indicators))
    reasons = list(privacy.indicators)
    if privacy.opt_out_mentioned:
        score += 2.0
        reasons.append("README mentions an opt-out")
    return CategoryScore(name="Privacy", score=round(_clamp(score), 1), reasons=reasons)


def score_deployment(m: RepoMetadata, content: Optional[ContentSignals]) -> Optional[CategoryScore]:
    if content is None:
        return None
    score, reasons = 0.0, []
    checks = [
        (content.has_dockerfile or content.has_compose, 3.0, "Container support", "No Dockerfile/compose"),
        (content.has_env_example, 2.0, "Documented environment config (.env.example)", "No .env.example"),
        (content.has_deploy_config, 2.0, "Deployment config present", "No deployment config"),
        (content.has_ci or m.has_ci_workflows, 2.0, "CI pipeline", "No CI pipeline"),
        (content.has_lockfile, 1.0, "Pinned via lockfile", "No lockfile"),
    ]
    for ok, pts, yes, no in checks:
        if ok:
            score += pts
        reasons.append(yes if ok else no)
    return CategoryScore(name="Deployment Readiness", score=round(_clamp(score), 1), reasons=reasons)


# weights are renormalized over whichever categories could be computed
_WEIGHTS = {
    "popularity": 0.17, "documentation": 0.12, "maintenance": 0.25, "security": 0.20,
    "setup_complexity": 0.10, "project_quality": 0.08, "privacy": 0.05, "deployment_readiness": 0.03,
}


def compute_scores(
    m: RepoMetadata,
    content: Optional[ContentSignals] = None,
    deps: Optional[DependencyReport] = None,
    privacy: Optional[PrivacyReport] = None,
    setup: Optional[SetupAnalysis] = None,
    insights: Optional[MaintenanceInsights] = None,
) -> ScoreBreakdown:
    cats = {
        "popularity": score_popularity(m),
        "documentation": score_documentation(m),
        "maintenance": score_maintenance(m, insights),
        "security": score_security(m, deps, content),
        "setup_complexity": score_setup_complexity(setup, content),
        "project_quality": score_project_quality(m, content),
        "privacy": score_privacy(privacy),
        "deployment_readiness": score_deployment(m, content),
    }
    present = {k: v for k, v in cats.items() if v is not None}
    total_weight = sum(_WEIGHTS[k] for k in present)
    overall = round(sum(v.score * _WEIGHTS[k] for k, v in present.items()) / total_weight, 1)
    return ScoreBreakdown(overall=overall, **cats)
