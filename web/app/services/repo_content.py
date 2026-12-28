from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from app.services.github_client import GitHubClient
from app.services.static_analysis import MANIFEST_FILES, analyze_tree, tree_facts

MAX_FILE_CHARS = 20_000
MAX_README_CHARS = 15_000


async def _empty() -> str:
    return ""


@dataclass
class RepoContent:
    signals: dict
    readme: str = ""
    files: dict[str, str] = field(default_factory=dict)  # root manifests: path -> text


async def fetch_repo_content(
    client: GitHubClient, owner: str, name: str, branch: str, tree: dict | None = None
) -> RepoContent:
    """README + up to 8 root manifest files, fetched concurrently. Pass the tree already
    fetched during metadata collection to avoid a duplicate call."""
    if tree is None:
        tree = await client.get_tree_or_empty(owner, name, branch)
    paths = [t["path"] for t in tree.get("tree", []) if t.get("type") == "blob"]
    has_readme = tree_facts(tree.get("tree", []))["readme_size"] is not None
    signals = analyze_tree(paths)
    signals["tree_truncated"] = bool(tree.get("truncated"))

    wanted = [p for p in paths if p in MANIFEST_FILES][:8]

    async def get(path: str):
        return path, await client.get_file_text(owner, name, path, MAX_FILE_CHARS)

    results = await asyncio.gather(
        client.get_readme_text(owner, name, MAX_README_CHARS) if has_readme else _empty(),
        *[get(p) for p in wanted],
        return_exceptions=True,
    )
    readme = results[0] if isinstance(results[0], str) else ""
    files = {
        r[0]: r[1] for r in results[1:] if isinstance(r, tuple) and r[1]
    }
    return RepoContent(signals=signals, readme=readme, files=files)
