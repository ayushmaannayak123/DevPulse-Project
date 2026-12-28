"""End-to-end tests: the real FastAPI app, real pipelines and real caching, with GitHub and the LLM faked (see fakes.py)."""
import uuid

import httpx
import pytest

from app.services import llm_report, repo_fetcher
from app.services.github_client import GitHubClient
from tests.fakes import CALLS, LLM_MODE, fake_llm


def search(client, **body):
    body.setdefault("query", "extract text from scanned PDFs")
    body.setdefault("limit", 3)
    body.setdefault("force_refresh", True)
    return client.post("/api/v1/search", json=body)


def test_search_end_to_end(client):
    r = search(client, constraints={"language": "python", "avoid_gpu": True})
    assert r.status_code == 200, r.text
    d = r.json()
    names = [x["metadata"]["full_name"] for x in d["results"]]
    assert names == ["fooocr/fooocr", "baz/gpu-ocr"]              # list dropped, unrelated hidden
    assert d["pool_size"] == 4 and d["analyzed"] == 3 and d["hidden_low_relevance"] == 1
    assert d["understood_as"] == "Extract text from scanned PDFs" and not d["degraded"]
    assert d["top_pick_summary"].startswith("Start with fooocr/fooocr")

    best, weak = d["results"]
    assert best["evidence_verified"] is True and best["fit_score"] == 9.0 and best["rank"] == 1
    assert weak["evidence_verified"] is False and weak["fit_score"] == 4.5   # 6 * 0.75: invented evidence marked down
    assert any("could not be verified" in f for f in weak["constraint_flags"])
    assert any("GPU" in f for f in weak["constraint_flags"])
    assert best["final_score"] > weak["final_score"]


def test_search_queries_sent_to_github(client):
    search(client, constraints={"language": "python"})
    qs = [c for c in CALLS if c.startswith("/search/repositories")]
    joined = " | ".join(qs)
    assert "language%3Apython" in joined or "language:python" in joined
    assert "archived" in joined and "stars" in joined
    assert "sort=stars" in joined                                  # famous-repo pass
    assert "topic%3Aocr" in joined or "topic:ocr" in joined        # topic pass; "Bad Topic!" was rejected
    low = [q.lower() for q in qs]
    assert all(q.count("language%3apython") == 1 for q in low)       # the model's own qualifier was stripped, ours added once
    assert not any("topic%3abad" in q for q in low)                  # invalid topic name rejected


def test_search_cache_and_degraded(client):
    first = search(client, force_refresh=True).json()
    n_calls = len(CALLS)
    again = client.post("/api/v1/search", json={"query": "extract text from scanned PDFs", "limit": 3}).json()
    assert again["cached"] is True and len(CALLS) == n_calls         # zero GitHub calls on a cache hit
    assert [x["metadata"]["full_name"] for x in again["results"]] == [x["metadata"]["full_name"] for x in first["results"]]

    query = f"a different degraded query {uuid.uuid4().hex}"            # new every run, so a reused database is fine
    LLM_MODE["fail"] = True                                         # degraded answers are labelled and NOT cached
    d = search(client, query=query).json()
    assert d["degraded"] is True and d["results"]
    assert any(w.startswith("Couldn't") for w in d["warnings"])
    assert all(x["evidence"] is None for x in d["results"])
    LLM_MODE["fail"] = False
    again = client.post("/api/v1/search", json={"query": query, "limit": 3}).json()
    assert again["cached"] is False


def test_vague_query_asks_for_clarification(client):
    d = search(client, query="something cool for my project").json()
    assert d["clarifying_question"] == "What should it do?"


def test_analyze_deep(client):
    r = client.post("/api/v1/analyze", json={"repo": "https://github.com/fooocr/fooocr", "force_refresh": True})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["report"]["executive_summary"] == "A fast OCR library."
    assert d["setup"]["difficulty"] == "easy" and d["setup"]["install_steps"] == ["pip install fooocr"]
    assert d["dependencies"]["total"] == 3 and d["dependencies"]["vulnerable"][0]["name"] == "requests"
    assert d["privacy"]["indicators"] and "posthog" in d["privacy"]["indicators"][0]
    assert d["content"]["has_tests"] and d["content"]["has_dockerfile"] and d["content"]["env_var_count"] == 2
    assert d["license_guide"]["category"] == "permissive"
    s = d["scores"]
    assert s["setup_complexity"] and s["project_quality"] and s["privacy"] and s["deployment_readiness"]
    assert any("known vulnerabilities" in x for x in s["security"]["reasons"])
    assert 0 <= s["overall"] <= 10
    assert d["responsiveness"]["median_pr_close_hours"] == 6.0 and d["responsiveness"]["pr_merge_rate"] == 1.0
    assert d["scorecard"]["score"] == 7.2 and d["scorecard"]["checks"][0]["name"] == "Code-Review"
    assert d["recommendation"]["label"] == "Use with caution"          # fake OSV reports a vulnerable dependency
    assert "vulnerabilities" in d["recommendation"]["reasons"][0]


def test_share_search_and_analysis_roundtrip(client):
    # Not cached yet -> a clear 404 rather than sharing nothing
    assert client.post("/api/v1/share", json={"kind": "search", "query": "never ran this one"}).status_code == 404
    assert client.post("/api/v1/share", json={"kind": "search"}).status_code == 400
    assert client.post("/api/v1/share", json={"kind": "analysis", "repo": "bad"}).status_code == 400

    search(client)  # caches the search
    s = client.post("/api/v1/share", json={"kind": "search", "query": "extract text from scanned PDFs", "limit": 3})
    assert s.status_code == 200, s.text
    link = client.get("/api/v1/shared/" + s.json()["id"]).json()
    assert link["kind"] == "search" and link["search"]["results"][0]["metadata"]["full_name"] == "fooocr/fooocr"
    assert s.json()["path"] == "/#s=" + s.json()["id"]

    client.post("/api/v1/analyze", json={"repo": "fooocr/fooocr", "force_refresh": True})
    a = client.post("/api/v1/share", json={"kind": "analysis", "repo": "fooocr/fooocr"})
    assert client.get("/api/v1/shared/" + a.json()["id"]).json()["analysis"]["metadata"]["full_name"] == "fooocr/fooocr"
    assert client.get("/api/v1/shared/doesnotexist").status_code == 404
    assert client.get("/api/v1/shared/x").status_code == 404


def test_rate_limit_returns_429_with_retry_after(client):
    from app import ratelimit
    ratelimit.limiter.budget = 6
    ratelimit.limiter._hits.clear()
    try:
        assert client.post("/api/v1/share", json={"kind": "search"}).status_code == 400   # cost 1, allowed
        fresh = {"repo": "fooocr/fooocr", "force_refresh": True}
        assert client.post("/api/v1/analyze", json=fresh).status_code == 200               # cost 3 (total 4)
        for _ in range(4):                                                                  # cached answers are free
            assert client.post("/api/v1/analyze", json={"repo": "fooocr/fooocr"}).status_code == 200
        r = client.post("/api/v1/analyze", json=fresh)                                      # would be 7 > 6
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0 and "allowance" in r.json()["detail"]
        assert client.get("/health").status_code == 200                                    # GETs never limited
    finally:
        ratelimit.limiter.budget = 0


def test_github_errors_become_502_not_500(client, monkeypatch):
    def forbidden(request):
        return httpx.Response(403, json={"message": "Resource not accessible"})

    def flaky(request):
        raise httpx.ConnectError("network down")

    for handler, text in ((forbidden, "refused"), (flaky, "reach GitHub")):
        monkeypatch.setattr(GitHubClient, "_make_client", staticmethod(
            lambda token, h=handler: httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(h))))
        GitHubClient._shared = None
        repo_fetcher._BUNDLE_CACHE._data.clear()
        r = client.post("/api/v1/analyze", json={"repo": "zzz/never-cached", "force_refresh": True})
        assert r.status_code == 502 and text in r.json()["detail"], (r.status_code, r.text)
    GitHubClient._shared = None


def test_analyze_missing_repo_is_404(client):
    assert client.post("/api/v1/analyze", json={"repo": "nobody/nothing"}).status_code == 404
    assert client.post("/api/v1/analyze", json={"repo": "not-a-repo"}).status_code == 400


def test_compare_export_beginner_alternatives(client):
    c = client.post("/api/v1/compare", json={"repos": ["fooocr/fooocr", "baz/gpu-ocr"]})
    assert c.status_code == 200, c.text
    assert c.json()["overall_winner"] in {"fooocr/fooocr", "baz/gpu-ocr"} and len(c.json()["repos"]) == 2

    e = client.post("/api/v1/export", json={"repo": "fooocr/fooocr"})
    assert e.status_code == 200 and e.text.startswith("# fooocr/fooocr")
    assert 'filename="fooocr-fooocr-report.md"' in e.headers["content-disposition"]

    b = client.post("/api/v1/beginner", json={"repo": "fooocr/fooocr"})
    assert b.status_code == 200, b.text
    assert b.json()["difficulty_for_beginners"] == "easy" and b.json()["steps"][0]["title"] == "Install"

    a = client.post("/api/v1/alternatives", json={"repo": "fooocr/fooocr", "limit": 3})
    assert a.status_code == 200, a.text
    assert "fooocr/fooocr" not in [x["metadata"]["full_name"] for x in a.json()["results"]]


def test_ui_and_health(client):
    assert client.get("/health").json() == {"status": "ok"}
    page = client.get("/")
    assert page.status_code == 200 and "Describe your problem" in page.text


def test_eval_harness_end_to_end_measures_accuracy_cost_and_speed(client, monkeypatch):
    """Runs the real harness against the real app (fake GitHub + fake LLM) and checks the numbers it reports."""
    import time

    from app import metering
    from app.services import eval_runner as er

    async def metered_llm(system, user):          # stands in for a provider: counts one call and some tokens
        metering.record_llm_call()
        metering.record_tokens(1000, 200)
        return await fake_llm(system, user)

    monkeypatch.setattr(llm_report, "call_llm", metered_llm)

    def post(path, body):
        t0 = time.perf_counter()
        r = client.post(path, json=body, headers={"X-DevPulse-Eval": "1"})
        return er.Reply(r.status_code, r.json(), dict(r.headers), time.perf_counter() - t0)

    questions = [
        {"id": "S01", "type": "search", "question": "extract text from scanned PDFs", "expected": ["fooocr/fooocr"]},
        {"id": "S02", "type": "search", "question": "something cool", "expected": [], "expect_clarification": True},
        {"id": "S03", "type": "search", "question": "extract text from scanned PDFs", "expected": ["nobody/nothing"]},
        {"id": "A01", "type": "alternatives", "repo": "fooocr/fooocr", "question": "alternatives to fooocr/fooocr", "expected": ["baz/gpu-ocr"]},
        {"id": "F01", "type": "fact", "repo": "fooocr/fooocr", "field": "license", "question": "license?", "expected": "mit"},
        {"id": "F02", "type": "fact", "repo": "fooocr/fooocr", "field": "created_year", "question": "year?", "expected": 2022},
        {"id": "F03", "type": "fact", "repo": "fooocr/fooocr", "field": "archived", "question": "archived?", "expected": True},
        {"id": "F04", "type": "fact", "repo": "nobody/nothing", "field": "license", "question": "license?", "expected": "MIT"},
        {"id": "L01", "type": "license", "spdx": "GPL-3.0", "use": "commercial_closed_source", "question": "gpl closed?", "expected": "no"},
    ]
    assert er.validate(questions) == []
    results = {r.id: r for r in er.run_all(questions, post, top_k=3)}

    assert results["S01"].correct and results["S01"].rank == 1
    assert results["S02"].correct and "What should it do" in results["S02"].got      # asked instead of guessing
    assert not results["S03"].correct and results["S03"].rank is None                # wrong answer is scored wrong
    assert results["A01"].correct
    assert results["F01"].correct and results["F02"].correct
    assert not results["F03"].correct                                                # key says archived, repo is not
    assert results["F04"].error.startswith("HTTP 404") and not results["F04"].correct  # failure recorded, run continues
    assert results["L01"].correct and results["L01"].cost_usd == 0

    s = results["S01"]
    assert s.llm_calls >= 3 and s.input_tokens == s.llm_calls * 1000 and s.output_tokens == s.llm_calls * 200
    assert s.github_calls > 10 and s.cost_usd == pytest.approx(s.input_tokens / 1e6 * er.DEFAULT_PRICE_IN + s.output_tokens / 1e6 * er.DEFAULT_PRICE_OUT, abs=1e-6)
    assert s.seconds > 0
    assert results["F01"].shared_with == 3                                           # one analysis served three questions
    assert results["F01"].cost_usd * 3 == pytest.approx(results["F02"].cost_usd * 3)

    summary = er.summarize(list(results.values()))
    assert summary["overall"]["questions"] == 9 and summary["overall"]["correct"] == 6
    assert summary["by_type"]["fact"]["accuracy"] == 0.5 and summary["by_type"]["search"]["hit@1"] == 0.5
    assert summary["overall"]["total_cost_usd"] > 0
    md = er.to_markdown(list(results.values()), summary, {"when": "now", "price_in": 0.1, "price_out": 0.4, "top_k": 3})
    assert "Wrong or failed answers (3)" in md and "S03" in md
    assert er.to_csv(list(results.values())).splitlines()[0].startswith("id,type,question,correct")


def test_eval_headers_are_opt_in(client):
    plain = client.post("/api/v1/share", json={"kind": "search"})
    assert not any(h.lower().startswith("x-devpulse-") for h in plain.headers)
    tagged = client.post("/api/v1/share", json={"kind": "search"}, headers={"X-DevPulse-Eval": "1"})
    assert tagged.headers["x-devpulse-llm-calls"] == "0" and tagged.headers["x-devpulse-github-calls"] == "0"
