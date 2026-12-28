"""Extra signals for DevPulse: maintainer responsiveness, OpenSSF Scorecard and a plain verdict.

The pure functions (response_stats, recommend) are unit tested. The fetchers degrade to None
on any failure, because none of these signals is worth failing an analysis over.
"""
from __future__ import annotations

import logging
import statistics
from datetime import datetime
from typing import Any, Optional

import httpx

from app.models.schemas import Recommendation, ResponseTimes, ScorecardCheck, ScorecardReport

logger = logging.getLogger(__name__)

SCORECARD_URL = "https://api.securityscorecards.dev/projects/github.com/{owner}/{name}"
MIN_SAMPLE = 5  # fewer closed items than this and a median means nothing


def _parse(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def _hours_open(item: dict) -> Optional[float]:
    start, end = _parse(item.get("created_at")), _parse(item.get("closed_at"))
    if not start or not end or end < start:
        return None
    return (end - start).total_seconds() / 3600


def _median(values: list[float]) -> Optional[float]:
    return round(statistics.median(values), 1) if len(values) >= MIN_SAMPLE else None


def response_stats(closed_prs: list[dict], closed_issues: list[dict]) -> ResponseTimes:
    """Median hours to close recent PRs and issues, plus the share of closed PRs that were merged."""
    pr_hours = [h for h in map(_hours_open, closed_prs) if h is not None]
    issue_hours = [h for h in map(_hours_open, closed_issues) if h is not None]
    merge_rate = None
    if len(closed_prs) >= MIN_SAMPLE:
        merge_rate = round(sum(1 for p in closed_prs if p.get("merged_at")) / len(closed_prs), 2)
    return ResponseTimes(
        median_pr_close_hours=_median(pr_hours),
        median_issue_close_hours=_median(issue_hours),
        pr_merge_rate=merge_rate,
        sample_prs=len(pr_hours),
        sample_issues=len(issue_hours),
    )


def describe_hours(hours: Optional[float]) -> str:
    if hours is None:
        return "not enough data"
    if hours < 1:
        return "under an hour"
    if hours < 48:
        return f"about {round(hours)} hours"
    return f"about {round(hours / 24)} days"


def recommend(scores: Any, forecast: str, vulnerable_count: int, has_license: bool,
              setup_score: Optional[float] = None) -> Recommendation:
    """Rule-based verdict with the reasons that produced it, so the label is never a black box."""
    overall = scores.overall
    maint = scores.maintenance.score
    docs = scores.documentation.score
    sec = scores.security.score
    reasons: list[str] = []
    cautions: list[str] = []

    if forecast in ("Abandoned", "At Risk"):
        cautions.append(f"Maintenance looks {forecast.lower()}")
    if vulnerable_count:
        cautions.append(f"{vulnerable_count} dependencies have known vulnerabilities" if vulnerable_count > 1
                        else "1 dependency has known vulnerabilities")
    if not has_license:
        cautions.append("No license, so you have no legal right to reuse it")
    if sec < 4:
        cautions.append("Weak security signals")

    if overall >= 7.5 and maint >= 6.5 and not cautions:
        label = "Production-ready"
        reasons.append("Strong overall score with healthy maintenance and no red flags")
    elif forecast == "Abandoned" or (not has_license) or overall < 4:
        label = "Avoid for new projects"
        reasons.extend(cautions or ["Low overall score"])
    elif cautions:
        label = "Use with caution"
        reasons.extend(cautions)
    elif docs >= 7 and (setup_score is None or setup_score >= 6):
        label = "Good for learning and prototypes"
        reasons.append("Well documented and straightforward to set up")
    else:
        label = "Fine for experiments"
        reasons.append("Decent signals, but not strong enough to call it production-ready")

    best_for: list[str] = []
    if docs >= 7 and (setup_score is None or setup_score >= 6):
        best_for.append("beginners")
    if maint >= 7 and not cautions:
        best_for.append("long-term use")
    if scores.popularity.score >= 8:
        best_for.append("finding community help")
    return Recommendation(label=label, reasons=reasons, best_for=best_for)


async def fetch_scorecard(owner: str, name: str, client: Optional[httpx.AsyncClient] = None) -> Optional[ScorecardReport]:
    """OpenSSF Scorecard result for the repo, if the project has been scanned. None otherwise."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=8.0)
    try:
        resp = await client.get(SCORECARD_URL.format(owner=owner, name=name))
        if resp.status_code != 200:
            return None
        data = resp.json()
        checks = [
            ScorecardCheck(name=c["name"], score=c["score"], reason=(c.get("reason") or "")[:160])
            for c in data.get("checks", [])
            if isinstance(c.get("score"), (int, float)) and c["score"] >= 0  # -1 means "not applicable"
        ]
        return ScorecardReport(score=float(data["score"]), date=str(data.get("date", ""))[:10], checks=checks)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        logger.info("Scorecard unavailable for %s/%s: %r", owner, name, e)
        return None
    finally:
        if own:
            await client.aclose()
