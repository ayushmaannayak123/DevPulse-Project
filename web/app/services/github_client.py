from __future__ import annotations

import asyncio
import base64
import re
from typing import Any, Optional

import httpx
from urllib.parse import quote
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from app import metering
from app.config import get_settings


class GitHubNotFoundError(Exception):
    pass


class GitHubRateLimitError(Exception):
    pass


_OWNER = re.compile(r"[A-Za-z0-9-]{1,39}")
_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")


def _worth_retrying(error: BaseException) -> bool:
    """Network trouble and GitHub's own errors can pass; a 401, 403 or 404 will not."""
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500
    return isinstance(error, httpx.RequestError)


def parse_repo_input(repo: str) -> tuple[str, str]:
    """
    Accepts 'owner/name' or a full GitHub URL and returns (owner, name).
    """
    repo = repo.strip().rstrip("/")
    repo = re.sub(r"^https?://(www\.)?github\.com/", "", repo)
    repo = re.sub(r"\.git$", "", repo)
    parts = repo.split("/")
    if len(parts) < 2 or not (_OWNER.fullmatch(parts[0]) and _NAME.fullmatch(parts[1])) or set(parts[1]) == {"."}:
        raise ValueError(f"Could not parse '{repo}' as a GitHub repo (expected owner/name)")
    return parts[0], parts[1]


class GitHubClient:
    """
    Thin async wrapper around the GitHub REST API, scoped to the endpoints
    the analysis pipeline needs. Raises GitHubNotFoundError / GitHubRateLimitError
    on the relevant HTTP statuses so callers can handle them explicitly.
    """

    # One pooled HTTP client shared by every request using the default token: reuses TCP/TLS
    # connections instead of paying a new handshake on every analysis.
    _shared: Optional[httpx.AsyncClient] = None

    def __init__(self, token: Optional[str] = None):
        settings = get_settings()
        self._owns_client = bool(token) and token != settings.github_token
        if self._owns_client:
            self._client = self._make_client(token)
        else:
            if GitHubClient._shared is None or GitHubClient._shared.is_closed:
                GitHubClient._shared = self._make_client(settings.github_token)
            self._client = GitHubClient._shared

    @staticmethod
    def _make_client(token: Optional[str]) -> httpx.AsyncClient:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return httpx.AsyncClient(
            base_url=get_settings().github_api_base,
            headers=headers,
            timeout=15.0,
            follow_redirects=True,  # GitHub answers 301 for renamed repos
            limits=httpx.Limits(max_connections=30, max_keepalive_connections=15),
        )

    async def aclose(self):
        """No-op for the shared client (it lives for the whole process); closes a private one."""
        if self._owns_client:
            await self._client.aclose()

    @classmethod
    async def close_shared(cls) -> None:
        if cls._shared is not None and not cls._shared.is_closed:
            await cls._shared.aclose()
        cls._shared = None

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        # Re-raise the ORIGINAL error instead of tenacity's RetryError so callers can catch it.
        retry=retry_if_exception(_worth_retrying),
        reraise=True,
    )
    async def _get(self, path: str, params: dict | None = None) -> httpx.Response:
        resp = await self._client.get(path, params=params)
        metering.record_github_call()
        if resp.status_code in (404, 409):  # 409 = empty repo on the git-trees endpoint
            raise GitHubNotFoundError(path)
        if resp.status_code == 429 or (
            resp.status_code == 403
            and (resp.headers.get("X-RateLimit-Remaining") == "0" or "Retry-After" in resp.headers)
        ):
            raise GitHubRateLimitError("GitHub's request limit is used up for now. Try again in a few minutes.")
        resp.raise_for_status()
        return resp

    @staticmethod
    def _total_from_link_header(resp: httpx.Response) -> Optional[int]:
        """
        GitHub paginates list endpoints; the 'last' page number in the Link header
        is a cheap way to get a total count without pulling every page.
        """
        link = resp.headers.get("Link")
        if not link:
            return None
        match = re.search(r'[?&]page=(\d+)>; rel="last"', link)
        return int(match.group(1)) if match else None

    async def get_repo(self, owner: str, name: str) -> dict[str, Any]:
        repo = (await self._get(f"/repos/{owner}/{name}")).json()
        if repo.get("private"):
            # The server's token may be able to read its owner's private repos. Visitors must not.
            raise GitHubNotFoundError(f"{owner}/{name}")
        return repo

    async def get_languages(self, owner: str, name: str) -> dict[str, int]:
        resp = await self._get(f"/repos/{owner}/{name}/languages")
        return resp.json()

    async def get_contributors_count(self, owner: str, name: str) -> Optional[int]:
        resp = await self._get(
            f"/repos/{owner}/{name}/contributors",
            params={"per_page": 1, "anon": "true"},
        )
        if resp.status_code == 204:
            return 0
        total = self._total_from_link_header(resp)
        if total is not None:
            return total
        return len(resp.json())

    async def get_releases_summary(self, owner: str, name: str) -> tuple[Optional[int], Optional[str]]:
        resp = await self._get(f"/repos/{owner}/{name}/releases", params={"per_page": 1})
        total = self._total_from_link_header(resp)
        data = resp.json()
        latest_at = data[0]["published_at"] if data else None
        if total is None:
            total = len(data)
        return total, latest_at

    async def _count(self, path: str, params: dict) -> int:
        """Total items of a list endpoint via the Link header (per_page=1 -> last page = count)."""
        resp = await self._get(path, params={**params, "per_page": 1})
        total = self._total_from_link_header(resp)
        return total if total is not None else len(resp.json())

    async def get_issue_pr_counts(self, owner: str, name: str, open_issues_and_prs: int) -> dict[str, int]:
        """
        Issue/PR open+closed counts using 3 calls on the generous core rate limit (5000/hr)
        instead of 4 calls on the Search API (30/min). GitHub's 'issues' endpoints include PRs,
        so issue counts are derived by subtracting the PR counts.
        """
        base = f"/repos/{owner}/{name}"
        open_prs, closed_prs, closed_all = await asyncio.gather(
            self._count(f"{base}/pulls", {"state": "open"}),
            self._count(f"{base}/pulls", {"state": "closed"}),
            self._count(f"{base}/issues", {"state": "closed"}),
        )
        return {
            "open_prs": open_prs,
            "closed_prs": closed_prs,
            "open_issues_count": max(0, open_issues_and_prs - open_prs),
            "closed_issues_count": max(0, closed_all - closed_prs),
        }

    async def get_recent_closed(self, owner: str, name: str, kind: str, limit: int = 30) -> list[dict[str, Any]]:
        """Most recently updated closed PRs ('pulls') or issues ('issues'), trimmed to the timestamps
        needed for response-time stats. The issues endpoint also returns PRs, which are filtered out."""
        resp = await self._get(
            f"/repos/{owner}/{name}/{kind}",
            params={"state": "closed", "per_page": limit, "sort": "updated", "direction": "desc"},
        )
        rows = resp.json()
        if kind == "issues":
            rows = [r for r in rows if "pull_request" not in r]
        return [{k: r.get(k) for k in ("created_at", "closed_at", "merged_at")} for r in rows]

    async def search_repositories(
        self, query: str, per_page: int = 10, sort: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """Searches GitHub repositories (best-match order unless `sort` is given, e.g. 'stars').
        The Search API has its own, lower rate limit (30 req/min when authenticated)."""
        params: dict[str, Any] = {"q": query, "per_page": per_page}
        if sort:
            params.update({"sort": sort, "order": "desc"})
        resp = await self._get("/search/repositories", params=params)
        return resp.json().get("items", [])

    async def get_tree(self, owner: str, name: str, ref: str) -> dict[str, Any]:
        """Full recursive file listing in ONE call (may be truncated for huge repos)."""
        resp = await self._get(
            f"/repos/{owner}/{name}/git/trees/{quote(ref, safe='')}", params={"recursive": "1"}
        )
        return resp.json()

    async def get_file_text(
        self, owner: str, name: str, path: str, max_chars: int = 20_000
    ) -> Optional[str]:
        try:
            resp = await self._get(f"/repos/{owner}/{name}/contents/{quote(path)}")
        except GitHubNotFoundError:
            return None
        data = resp.json()
        if isinstance(data, dict) and data.get("encoding") == "base64" and data.get("content"):
            return base64.b64decode(data["content"]).decode("utf-8", "replace")[:max_chars]
        return None

    async def get_readme_text(self, owner: str, name: str, max_chars: int = 15_000) -> str:
        try:
            resp = await self._get(f"/repos/{owner}/{name}/readme")
        except GitHubNotFoundError:
            return ""
        data = resp.json()
        if data.get("encoding") == "base64" and data.get("content"):
            return base64.b64decode(data["content"]).decode("utf-8", "replace")[:max_chars]
        return ""

    async def get_commit_activity(self, owner: str, name: str) -> Optional[list[int]]:
        """Weekly commit totals for the last 52 weeks. GitHub computes this lazily and
        answers 202 on the first request — we treat that as 'not available yet'."""
        resp = await self._get(f"/repos/{owner}/{name}/stats/commit_activity")
        if resp.status_code != 200:
            return None
        data = resp.json()
        return [w.get("total", 0) for w in data] if isinstance(data, list) and data else None

    async def get_contributor_totals(self, owner: str, name: str) -> Optional[list[int]]:
        resp = await self._get(f"/repos/{owner}/{name}/stats/contributors")
        if resp.status_code != 200:
            return None
        data = resp.json()
        return [c.get("total", 0) for c in data] if isinstance(data, list) and data else None

    async def get_tree_or_empty(self, owner: str, name: str, ref: str) -> dict[str, Any]:
        """Like get_tree, but an empty repo (404/409) yields an empty tree instead of an error."""
        try:
            return await self.get_tree(owner, name, ref)
        except GitHubNotFoundError:
            return {"tree": [], "truncated": False}
