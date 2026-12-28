from __future__ import annotations

import asyncio
from typing import Any, Optional

from app.models.schemas import RepoMetadata
from app.services.github_client import GitHubClient, parse_repo_input
from app.services.static_analysis import tree_facts
from app.utils import TTLCache

# Short-lived: lets "Analyze in depth" right after a search reuse what was just fetched.
# Huge trees are not cached, to bound memory.
_BUNDLE_CACHE = TTLCache(ttl_seconds=600, max_items=32)
_MAX_CACHED_TREE_ITEMS = 20_000


async def fetch_repo_bundle(
    repo_input: str, github_token: Optional[str] = None
) -> tuple[RepoMetadata, dict[str, Any]]:
    """Returns (metadata, git tree). 8 API calls total, all on the core rate limit:
    repo, languages, contributors, releases, tree, and 3 issue/PR counts."""
    owner, name = parse_repo_input(repo_input)
    key = f"{owner}/{name}".lower()
    if github_token is None:
        hit = _BUNDLE_CACHE.get(key)
        if hit is not None:
            return hit

    client = GitHubClient(token=github_token)
    try:
        repo = await client.get_repo(owner, name)
        languages, contributors_count, (release_count, latest_release_at), tree, counts = await asyncio.gather(
            client.get_languages(owner, name),
            client.get_contributors_count(owner, name),
            client.get_releases_summary(owner, name),
            client.get_tree_or_empty(owner, name, repo.get("default_branch", "main")),
            client.get_issue_pr_counts(owner, name, repo.get("open_issues_count", 0)),
        )
    finally:
        await client.aclose()

    facts = tree_facts(tree.get("tree", []))
    metadata = RepoMetadata(
        owner=repo["owner"]["login"],
        name=repo["name"],
        full_name=repo["full_name"],
        description=repo.get("description"),
        url=repo["html_url"],
        homepage=repo.get("homepage") or None,
        primary_language=repo.get("language"),
        languages=languages,
        license=(repo.get("license") or {}).get("spdx_id"),
        stars=repo.get("stargazers_count", 0),
        forks=repo.get("forks_count", 0),
        watchers=repo.get("subscribers_count", 0),
        open_issues=repo.get("open_issues_count", 0),
        default_branch=repo.get("default_branch", "main"),
        created_at=repo.get("created_at"),
        pushed_at=repo.get("pushed_at"),
        is_archived=repo.get("archived", False),
        is_fork=repo.get("fork", False),
        size_kb=repo.get("size", 0),
        topics=repo.get("topics", []),
        has_wiki=repo.get("has_wiki", False),
        contributors_count=contributors_count,
        release_count=release_count,
        latest_release_at=latest_release_at,
        readme_length_chars=facts["readme_size"],
        has_contributing_guide=facts["has_contributing"],
        has_security_policy=facts["has_security"],
        has_ci_workflows=facts["has_ci"],
        open_prs=counts.get("open_prs"),
        closed_prs=counts.get("closed_prs"),
        open_issues_count=counts.get("open_issues_count"),
        closed_issues_count=counts.get("closed_issues_count"),
    )
    if github_token is None and len(tree.get("tree", [])) <= _MAX_CACHED_TREE_ITEMS:
        _BUNDLE_CACHE.set(key, (metadata, tree))
    return metadata, tree


async def fetch_repo_metadata(repo_input: str, github_token: Optional[str] = None) -> RepoMetadata:
    return (await fetch_repo_bundle(repo_input, github_token))[0]
