"""Things that only go wrong against the real GitHub and Gemini, replayed with canned replies."""
import asyncio

import httpx
import pytest

from app.config import get_settings
from app.services import llm_report
from app.services.badge import render_badge
from app.services.github_client import GitHubClient, GitHubNotFoundError, GitHubRateLimitError, parse_repo_input

from tests.fakes import LLM_MODE

KEY = "secret-key"
REAL_MAKE_CLIENT = GitHubClient._make_client  # taken before the shared client fixture replaces it
OK = {"candidates": [{"content": {"parts": [{"text": "thinking", "thought": True}, {"text": '{"a":'}, {"text": "1}"}]}}],
      "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2}}


@pytest.fixture
def gemini(monkeypatch):
    """Set replies per model; returns the list of requests that were made."""
    replies, seen, waits = {}, [], []
    s = get_settings()
    for name, value in dict(gemini_api_key=KEY, gemini_model="main", gemini_fallback_model="spare").items():
        monkeypatch.setattr(s, name, value)

    def handler(request):
        seen.append(request)
        queue = replies["main" if "/main:" in str(request.url) else "spare"]
        status, body = queue.pop(0) if len(queue) > 1 else queue[0]
        return httpx.Response(status, json=body)

    real = httpx.AsyncClient
    monkeypatch.setattr(llm_report.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(handler), **k))

    async def no_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(llm_report.asyncio, "sleep", no_sleep)
    return replies, seen, waits


def ask():
    return asyncio.run(llm_report._call_gemini("system", "user"))


def test_gemini_reply_is_joined_without_the_thinking_part(gemini):
    replies, seen, _ = gemini
    replies["main"] = [(200, OK)]
    assert ask() == '{"a":1}'
    assert KEY not in str(seen[0].url) and seen[0].headers["x-goog-api-key"] == KEY


@pytest.mark.parametrize("status", [404, 429, 503])
def test_fallback_model_is_used_when_the_main_one_cannot_answer(gemini, status):
    replies, seen, waits = gemini
    replies.update(main=[(status, {})], spare=[(200, OK)])
    assert ask() == '{"a":1}' and len(seen) == 2 and not waits


def test_waits_once_when_both_models_are_over_the_minute_limit(gemini):
    replies, _, waits = gemini
    busy = (429, {"error": {"details": [{"retryDelay": "7s"}]}})
    replies.update(main=[busy, (200, OK)], spare=[busy])
    assert ask() == '{"a":1}' and waits == [7.0]


@pytest.mark.parametrize("main,spare,calls", [
    ((400, {}), (200, OK), 1),                                                     # bad key: do not try again
    ((429, {"error": {"details": [{"retryDelay": "3600s"}]}}),) * 2 + (2,),        # daily limit: do not wait an hour
    ((404, {}), (404, {}), 2),
    ((200, {"candidates": [{"finishReason": "SAFETY"}]}), (200, OK), 1),
])
def test_gemini_failures_are_reported_without_the_key(gemini, main, spare, calls):
    replies, seen, waits = gemini
    replies.update(main=[main], spare=[spare])
    with pytest.raises(llm_report.LLMError) as e:
        ask()
    assert KEY not in str(e.value) and len(seen) == calls and not waits


def github(handler, monkeypatch):
    monkeypatch.setattr(GitHubClient, "_shared", None)

    def make(token):
        c = REAL_MAKE_CLIENT(token)
        c._transport = httpx.MockTransport(handler)
        c._mounts = {}
        return c

    monkeypatch.setattr(GitHubClient, "_make_client", staticmethod(make))
    return GitHubClient()


def test_renamed_repo_is_followed(monkeypatch):
    def handler(request):
        if request.url.path == "/repos/old/name":
            return httpx.Response(301, headers={"Location": "https://api.github.com/repositories/1"})
        return httpx.Response(200, json={"full_name": "new/name", "private": False})

    assert asyncio.run(github(handler, monkeypatch).get_repo("old", "name"))["full_name"] == "new/name"


def test_private_repos_of_the_token_owner_stay_hidden(monkeypatch):
    c = github(lambda r: httpx.Response(200, json={"full_name": "me/secret", "private": True}), monkeypatch)
    with pytest.raises(GitHubNotFoundError):
        asyncio.run(c.get_repo("me", "secret"))


@pytest.mark.parametrize("status,headers,error", [
    (403, {"X-RateLimit-Remaining": "0"}, GitHubRateLimitError),
    (403, {"Retry-After": "60"}, GitHubRateLimitError),
    (429, {}, GitHubRateLimitError),
    (401, {}, httpx.HTTPStatusError),
])
def test_github_refusals_are_not_repeated(monkeypatch, status, headers, error):
    calls = []
    c = github(lambda r: calls.append(1) or httpx.Response(status, headers=headers, json={}), monkeypatch)
    with pytest.raises(error):
        asyncio.run(c.get_repo("a", "b"))
    assert len(calls) == 1


@pytest.mark.parametrize("bad", ["a/..", "a/b?x=1", "../b", "a b/c", "a/b%2f", "a/"])
def test_strange_repo_names_are_rejected(bad):
    with pytest.raises(ValueError):
        parse_repo_input(bad)


def test_report_without_ai_still_works_and_is_not_kept(client):
    body = {"repo": "baz/gpu-ocr", "force_refresh": True}
    LLM_MODE["fail"] = True
    r = client.post("/api/v1/analyze", json=body)
    assert r.status_code == 200 and r.json()["report"]["ai_written"] is False
    assert r.json()["scores"]["overall"] > 0 and r.json()["dependencies"]["total"] == 3
    LLM_MODE["fail"] = False
    again = client.post("/api/v1/analyze", json={"repo": "baz/gpu-ocr"}).json()
    assert again["report"]["ai_written"] is True


def test_badge(client):
    client.post("/api/v1/analyze", json={"repo": "fooocr/fooocr"})
    b = client.get("/api/v1/badge/fooOCR/fooocr.svg")
    assert b.status_code == 200 and b.headers["content-type"].startswith("image/svg+xml") and "/ 10" in b.text
    assert "not analyzed" in client.get("/api/v1/badge/nobody/nothing.svg").text
    assert "7 / 10" in render_badge(7.0)


def test_daily_budget_covers_everyone(client):
    from app import ratelimit
    ratelimit.daily_limiter.budget = 3
    ratelimit.daily_limiter._hits.clear()
    try:
        fresh = {"repo": "fooocr/fooocr", "force_refresh": True}
        assert client.post("/api/v1/analyze", json=fresh).status_code == 200
        r = client.post("/api/v1/analyze", json=fresh)
        assert r.status_code == 429 and "today" in r.json()["detail"]
        assert client.post("/api/v1/analyze", json={"repo": "fooocr/fooocr"}).status_code == 200   # saved, so free
    finally:
        ratelimit.daily_limiter.budget = 0
