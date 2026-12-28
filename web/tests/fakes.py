"""The running app with GitHub and the LLM replaced by canned replies, shared by all end-to-end tests."""
import base64
import json
import os
import re

import pytest

DB_FILE = "./_integration_test.db"
os.environ.update(DATABASE_URL=os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{DB_FILE}", LLM_PROVIDER="ollama", GITHUB_TOKEN="", RATE_LIMIT_PER_HOUR="0")

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app.services import llm_report  # noqa: E402
from app.services import repo_fetcher  # noqa: E402
from app.services import search as search_mod  # noqa: E402
from app.services.github_client import GitHubClient  # noqa: E402

READMES = {
    "fooocr/fooocr": "# FooOCR\n\nFooOCR is a fast text recognition library for scanned PDFs. Works on Windows, Linux and macOS.\n\n## Install\n\n```\npip install fooocr\n```\n",
    "bar/awesome-ocr": "# Awesome OCR\n\nA curated list of OCR resources.\n",
    "baz/gpu-ocr": "# gpu-ocr\n\nRequires an NVIDIA GPU with CUDA. Linux only.\n",
    "qux/gallery": "# Gallery\n\nShow your photos.\n",
}
META = {
    "fooocr/fooocr": ("FooOCR is a fast text recognition library for scanned PDFs", ["ocr", "pdf"], 5000, "MIT", "Python"),
    "bar/awesome-ocr": ("A curated list of OCR resources", ["awesome", "ocr"], 3000, "CC0-1.0", None),
    "baz/gpu-ocr": ("GPU accelerated OCR using CUDA", ["ocr", "cuda"], 800, "GPL-3.0", "Python"),
    "qux/gallery": ("Image gallery app", ["gallery"], 100, "MIT", "JavaScript"),
}
FILES = {
    "requirements.txt": "requests==2.0.0\nfastapi==0.115.0\nposthog==3.0.0\n",
    "Dockerfile": "FROM python:3.12\n",
    ".env.example": "API_KEY=\nDEBUG=\n",
}
TREE = [
    {"path": "README.md", "type": "blob", "size": 3000},
    {"path": "SECURITY.md", "type": "blob", "size": 50},
    {"path": "requirements.txt", "type": "blob", "size": 60},
    {"path": "Dockerfile", "type": "blob", "size": 20},
    {"path": ".env.example", "type": "blob", "size": 20},
    {"path": "tests/test_a.py", "type": "blob", "size": 20},
    {"path": ".github/workflows/ci.yml", "type": "blob", "size": 20},
    {"path": "src/foo.py", "type": "blob", "size": 20},
]
CALLS: list[str] = []


def _b64(text: str) -> dict:
    return {"encoding": "base64", "content": base64.b64encode(text.encode()).decode()}


def _repo_json(name: str) -> dict:
    desc, topics, stars, lic, lang = META[name]
    owner, repo = name.split("/")
    return {
        "owner": {"login": owner}, "name": repo, "full_name": name, "description": desc,
        "html_url": f"https://github.com/{name}", "homepage": None, "language": lang,
        "license": {"spdx_id": lic}, "stargazers_count": stars, "forks_count": stars // 10,
        "subscribers_count": 20, "open_issues_count": 3, "default_branch": "main",
        "created_at": "2022-01-01T00:00:00Z", "pushed_at": "2026-11-20T00:00:00Z",
        "archived": False, "fork": False, "size": 100, "topics": topics, "has_wiki": True,
    }


def github_handler(request: httpx.Request) -> httpx.Response:
    path, query = request.url.path, str(request.url.query, "utf-8") if isinstance(request.url.query, bytes) else request.url.query
    CALLS.append(f"{path}?{query}")
    if path == "/search/repositories":
        return httpx.Response(200, json={"items": [
            {**_repo_json(n), "stargazers_count": META[n][2]} for n in META
        ]})
    m = re.match(r"^/repos/([^/]+)/([^/]+)(/.*)?$", path)
    if not m or f"{m.group(1)}/{m.group(2)}" not in META:
        return httpx.Response(404, json={"message": "Not Found"})
    name, rest = f"{m.group(1)}/{m.group(2)}", m.group(3) or ""
    if rest == "":
        return httpx.Response(200, json=_repo_json(name))
    if rest == "/languages":
        return httpx.Response(200, json={"Python": 1000})
    if rest == "/contributors":
        return httpx.Response(200, json=[{"login": "a"}])
    if rest == "/releases":
        return httpx.Response(200, json=[{"published_at": "2026-10-01T00:00:00Z"}])
    if rest.startswith("/git/trees/"):
        return httpx.Response(200, json={"tree": TREE, "truncated": False})
    if rest in ("/pulls", "/issues"):
        if "per_page=30" in query:  # recent-closed sample used for response times
            rows = [{"created_at": f"2026-10-0{i}T00:00:00Z", "closed_at": f"2026-10-0{i}T06:00:00Z",
                     **({"merged_at": f"2026-10-0{i}T06:00:00Z"} if rest == "/pulls" else {})} for i in range(1, 7)]
            return httpx.Response(200, json=rows)
        return httpx.Response(200, json=[])
    if rest == "/readme":
        return httpx.Response(200, json={**_b64(READMES[name]), "size": len(READMES[name])})
    if rest.startswith("/contents/"):
        f = rest[len("/contents/"):]
        return httpx.Response(200, json=_b64(FILES[f])) if f in FILES else httpx.Response(404, json={})
    if rest.startswith("/stats/"):
        return httpx.Response(202, json={})
    return httpx.Response(404, json={"message": "Not Found"})


LLM_MODE = {"fail": False}


async def fake_llm(system: str, user: str) -> str:
    if LLM_MODE["fail"]:
        raise httpx.ConnectError("llm down")
    if system is search_mod.INTENT_SYSTEM:
        if "something cool" in user:
            return json.dumps({"core_need": "unclear", "kind_wanted": "any", "queries": ["cool project"], "topics": [],
                               "too_vague": True, "clarifying_question": "What should it do?"})
        return json.dumps({"core_need": "Extract text from scanned PDFs", "kind_wanted": "library",
                           "queries": ["pdf ocr", "scanned pdf text", "language:python bad"], "topics": ["ocr", "Bad Topic!"],
                           "too_vague": False, "clarifying_question": ""})
    if system is search_mod.TRIAGE_SYSTEM:
        rel = {"fooocr/fooocr": (9, "library"), "bar/awesome-ocr": (8, "list"),
               "baz/gpu-ocr": (7, "library"), "qux/gallery": (1, "app")}
        names = [c["n"] for c in json.loads(user)["candidates"]]
        return json.dumps({"items": [{"n": n, "rel": rel[n][0], "kind": rel[n][1]} for n in names]})
    if system is search_mod.JUDGE_SYSTEM:
        judged = {
            "fooocr/fooocr": dict(fit=9, confidence="high", evidence="fast text recognition library for scanned PDFs",
                                  why_it_fits="Purpose-built for OCR on scanned PDFs.", caveat=""),
            "baz/gpu-ocr": dict(fit=6, confidence="medium", evidence="blazing neural engine with sub-ms latency",
                                why_it_fits="OCR, but GPU-centric.", caveat="Needs CUDA."),
            "qux/gallery": dict(fit=1, confidence="high", evidence="Show your photos", why_it_fits="Unrelated.", caveat=""),
        }
        names = [c["full_name"] for c in json.loads(user)["candidates"]]
        return json.dumps({"results": [{"full_name": n, **judged[n]} for n in names]})
    if system is llm_report.SYSTEM_PROMPT:
        return json.dumps({"executive_summary": "A fast OCR library.", "advantages": ["Fast"], "disadvantages": ["Young"],
                           "setup_notes": "pip install it.", "recommendation": "Good for PDF text extraction."})
    if "simulating a first-time installation" in system:
        return json.dumps({"difficulty": "easy", "estimated_minutes": 5, "required_software": ["Python 3.11"],
                           "external_services": [], "env_vars": ["API_KEY"], "gpu_required": False, "os_support": ["windows"],
                           "install_steps": ["pip install fooocr"], "common_errors": [{"error": "pip missing", "fix": "install pip"}],
                           "challenges": []})
    if "NEW to the technology" in system:
        return "```json\n" + json.dumps({"what_it_does": "Reads text from PDFs.", "who_its_for": "Beginners.",
                                         "difficulty_for_beginners": "Easy", "prerequisites": ["Python"], "learn_first": ["pip"],
                                         "steps": [{"title": "Install", "explanation": "Run pip install."}],
                                         "common_mistakes": ["Wrong Python"], "verdict": "Good start."}) + "\n```"
    raise AssertionError(f"unexpected LLM call: {system[:60]}")


@pytest.fixture(scope="session")
def client():
    mp = pytest.MonkeyPatch()
    mp.setattr(GitHubClient, "_make_client", staticmethod(
        lambda token: httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(github_handler))))
    mp.setattr(llm_report, "call_llm", fake_llm)

    async def fake_osv(deps):
        versioned = [d for d in deps if d.version]
        return {"checked": len(versioned), "vulnerable": [{"name": "requests", "version": "2.0.0", "ids": ["GHSA-test"]}]}

    from app.services import analysis
    mp.setattr(analysis, "check_vulnerabilities", fake_osv)

    async def fake_scorecard(owner, name, client=None):
        from app.models.schemas import ScorecardCheck, ScorecardReport
        return ScorecardReport(score=7.2, date="2026-11-01", checks=[ScorecardCheck(name="Code-Review", score=8)])

    mp.setattr(analysis, "fetch_scorecard", fake_scorecard)
    with TestClient(app) as c:
        yield c
    mp.undo()
    if os.path.exists(DB_FILE):
        os.remove(DB_FILE)


@pytest.fixture(autouse=True)
def fresh_state():
    CALLS.clear()
    LLM_MODE["fail"] = False
    repo_fetcher._BUNDLE_CACHE._data.clear()


