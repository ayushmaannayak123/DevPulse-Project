from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


class AnalyzeRequest(BaseModel):
    repo: str = Field(
        ...,
        description="Repo as 'owner/name' or a full GitHub URL",
        examples=["fastapi/fastapi", "https://github.com/fastapi/fastapi"],
    )
    force_refresh: bool = Field(
        default=False, description="Bypass the cache and re-analyze even if a fresh entry exists"
    )


class RepoMetadata(BaseModel):
    owner: str
    name: str
    full_name: str
    description: Optional[str] = None
    url: str
    homepage: Optional[str] = None
    primary_language: Optional[str] = None
    languages: dict[str, int] = Field(default_factory=dict)
    license: Optional[str] = None
    stars: int = 0
    forks: int = 0
    watchers: int = 0
    open_issues: int = 0
    default_branch: str = "main"
    created_at: Optional[datetime] = None
    pushed_at: Optional[datetime] = None
    is_archived: bool = False
    is_fork: bool = False
    size_kb: int = 0
    topics: list[str] = Field(default_factory=list)
    has_wiki: bool = False
    contributors_count: Optional[int] = None
    release_count: Optional[int] = None
    latest_release_at: Optional[datetime] = None
    readme_length_chars: Optional[int] = None
    has_contributing_guide: bool = False
    has_security_policy: bool = False
    has_ci_workflows: bool = False
    open_prs: Optional[int] = None
    closed_prs: Optional[int] = None
    open_issues_count: Optional[int] = None
    closed_issues_count: Optional[int] = None


class CategoryScore(BaseModel):
    name: str
    score: float = Field(..., ge=0, le=10)
    reasons: list[str] = Field(default_factory=list)


class ScoreBreakdown(BaseModel):
    popularity: CategoryScore
    documentation: CategoryScore
    maintenance: CategoryScore
    security: CategoryScore
    overall: float = Field(..., ge=0, le=10)
    # Deep-analysis categories (None when the repo's files couldn't be read)
    setup_complexity: Optional[CategoryScore] = None  # 10 = very easy to set up
    project_quality: Optional[CategoryScore] = None
    privacy: Optional[CategoryScore] = None
    deployment_readiness: Optional[CategoryScore] = None


class NarrativeReport(BaseModel):
    ai_written: bool = True  # False when the AI step was unavailable and this is measured data only
    executive_summary: str
    advantages: list[str]
    disadvantages: list[str]
    setup_notes: str
    recommendation: str


class ContentSignals(BaseModel):
    """Facts read from the repo's actual file tree and manifests."""
    total_files: int = 0
    tree_truncated: bool = False
    top_level_dirs: list[str] = Field(default_factory=list)
    has_tests: bool = False
    has_docs_dir: bool = False
    has_examples: bool = False
    has_issue_templates: bool = False
    has_pr_template: bool = False
    has_codeowners: bool = False
    has_dockerfile: bool = False
    has_compose: bool = False
    has_ci: bool = False
    has_deploy_config: bool = False
    has_env_example: bool = False
    has_changelog: bool = False
    has_lockfile: bool = False
    binary_files: list[str] = Field(default_factory=list)
    install_scripts: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    gpu_mentioned: bool = False
    env_var_count: int = 0


class VulnerableDependency(BaseModel):
    name: str
    version: str
    ids: list[str] = Field(default_factory=list)


class DependencyReport(BaseModel):
    total: int
    ecosystems: list[str] = Field(default_factory=list)
    top_dependencies: list[str] = Field(default_factory=list)
    checked_for_vulnerabilities: int = 0
    unchecked_without_version: int = 0
    vulnerable: list[VulnerableDependency] = Field(default_factory=list)
    osv_available: bool = True
    note: str = (
        "Only dependencies with a known version are checked against OSV.dev; "
        "version ranges are approximated by their base version."
    )


class PrivacyReport(BaseModel):
    indicators: list[str] = Field(default_factory=list)
    opt_out_mentioned: bool = False
    note: str = "Heuristic: based on dependencies and README text, not a code audit."


class SetupError(BaseModel):
    error: str
    fix: str


class SetupAnalysis(BaseModel):
    """LLM-generated install walkthrough, grounded ONLY in the repo's README/manifests."""
    difficulty: str = "unknown"  # easy | moderate | hard | unknown
    estimated_minutes: Optional[int] = None
    required_software: list[str] = Field(default_factory=list)
    external_services: list[str] = Field(default_factory=list)
    env_vars: list[str] = Field(default_factory=list)
    gpu_required: Optional[bool] = None
    os_support: list[str] = Field(default_factory=list)
    install_steps: list[str] = Field(default_factory=list)
    common_errors: list[SetupError] = Field(default_factory=list)
    challenges: list[str] = Field(default_factory=list)
    grounded_in: list[str] = Field(default_factory=list)


class LicenseGuide(BaseModel):
    spdx: Optional[str] = None
    category: str
    personal: str
    commercial_closed_source: str
    open_source_derivative: str
    summary: str
    disclaimer: str


class MaintenanceInsights(BaseModel):
    bus_factor: Optional[int] = Field(default=None, description="People needed to cover 50% of commits")
    top_contributor_share: Optional[float] = None
    weekly_commits_last_13: Optional[int] = None
    trend: str = "unknown"
    forecast: str = "Unknown"  # Very Active | Stable | Slowing Down | At Risk | Abandoned


class ResponseTimes(BaseModel):
    median_pr_close_hours: Optional[float] = None
    median_issue_close_hours: Optional[float] = None
    pr_merge_rate: Optional[float] = Field(default=None, description="Share of recently closed PRs that were merged")
    sample_prs: int = 0
    sample_issues: int = 0


class ScorecardCheck(BaseModel):
    name: str
    score: float
    reason: str = ""


class ScorecardReport(BaseModel):
    score: float = Field(description="OpenSSF Scorecard aggregate, 0-10")
    date: str = ""
    checks: list[ScorecardCheck] = Field(default_factory=list)


class Recommendation(BaseModel):
    label: str
    reasons: list[str] = Field(default_factory=list)
    best_for: list[str] = Field(default_factory=list)


class RepoAnalysisResponse(BaseModel):
    metadata: RepoMetadata
    scores: ScoreBreakdown
    report: NarrativeReport
    cached: bool = False
    content: Optional[ContentSignals] = None
    dependencies: Optional[DependencyReport] = None
    privacy: Optional[PrivacyReport] = None
    setup: Optional[SetupAnalysis] = None
    license_guide: Optional[LicenseGuide] = None
    maintenance: Optional[MaintenanceInsights] = None
    responsiveness: Optional[ResponseTimes] = None
    scorecard: Optional[ScorecardReport] = None
    recommendation: Optional[Recommendation] = None


class SearchConstraints(BaseModel):
    language: Optional[str] = Field(default=None, examples=["python"])
    intended_use: Optional[Literal["personal", "commercial_closed_source", "open_source"]] = None
    os: Optional[str] = Field(default=None, examples=["windows"])
    avoid_gpu: bool = False
    notes: Optional[str] = Field(default=None, description="Any other constraint, in plain words")


class SearchRequest(BaseModel):
    query: str = Field(
        ...,
        min_length=3,
        description="Describe your problem or need in plain language",
        examples=["I need a lightweight library to extract text from scanned PDFs in Python"],
    )
    limit: int = Field(default=5, ge=1, le=8, description="How many repos to analyze and rank")
    constraints: Optional[SearchConstraints] = None
    force_refresh: bool = Field(default=False, description="Skip the search cache")


class SearchResultItem(BaseModel):
    rank: int
    metadata: RepoMetadata
    scores: ScoreBreakdown
    fit_score: Optional[float] = Field(
        default=None, description="0-10: how well this repo fits the stated problem (LLM-judged)"
    )
    final_score: float = Field(description="Blend of fit_score and overall quality score")
    why_it_fits: str
    constraint_flags: list[str] = Field(default_factory=list)
    confidence: Optional[str] = Field(default=None, description="LLM's confidence in the fit: high | medium | low")
    evidence: Optional[str] = Field(default=None, description="Phrase from the repo's own text that supports the fit")
    evidence_verified: Optional[bool] = Field(default=None, description="True if the evidence really appears in the repo's text")


class SearchResponse(BaseModel):
    query: str
    search_queries_used: list[str]
    top_pick_summary: str
    results: list[SearchResultItem]
    warnings: list[str] = Field(default_factory=list)
    cached: bool = False
    degraded: bool = Field(default=False, description="True if an LLM step failed or was unavailable")
    understood_as: str = ""
    clarifying_question: str = ""
    pool_size: int = Field(default=0, description="Candidates screened")
    analyzed: int = Field(default=0, description="Candidates read in depth")
    hidden_low_relevance: int = 0


class CompareRequest(BaseModel):
    repos: list[str] = Field(..., min_length=2, max_length=4)


class CompareResponse(BaseModel):
    repos: list[RepoAnalysisResponse]
    best_for: dict[str, str] = Field(description="category -> full_name of the strongest repo")
    overall_winner: str


class AlternativesRequest(BaseModel):
    repo: str
    limit: int = Field(default=5, ge=1, le=8)


class BeginnerStep(BaseModel):
    title: str
    explanation: str


class BeginnerGuide(BaseModel):
    repo: str
    what_it_does: str
    who_its_for: str = ""
    difficulty_for_beginners: str = "unknown"
    prerequisites: list[str] = Field(default_factory=list)
    learn_first: list[str] = Field(default_factory=list)
    steps: list[BeginnerStep] = Field(default_factory=list)
    common_mistakes: list[str] = Field(default_factory=list)
    verdict: str = ""


class ShareRequest(BaseModel):
    kind: Literal["search", "analysis"]
    repo: Optional[str] = Field(default=None, description="For kind=analysis")
    query: Optional[str] = Field(default=None, description="For kind=search")
    limit: int = Field(default=5, ge=1, le=8)
    constraints: Optional[SearchConstraints] = None


class ShareResponse(BaseModel):
    id: str
    path: str


class SharedView(BaseModel):
    kind: Literal["search", "analysis"]
    created_at: str
    search: Optional["SearchResponse"] = None
    analysis: Optional[RepoAnalysisResponse] = None
