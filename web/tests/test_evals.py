import asyncio
import json
from pathlib import Path

import httpx
import pytest

from app import metering
from app.services import eval_runner as er

QUESTIONS = Path(__file__).resolve().parent.parent / "evals" / "questions.json"


def test_question_file_is_well_formed_and_has_100_questions():
    qs = er.load_questions(QUESTIONS)
    assert er.validate(qs) == []
    assert len(qs) == 100
    counts = {t: sum(q["type"] == t for q in qs) for t in er.TYPES}
    assert counts == {"search": 30, "alternatives": 15, "fact": 40, "license": 15}
    assert len({q["id"] for q in qs}) == 100
    assert len({q["question"] for q in qs}) >= 95            # near-duplicates would inflate accuracy
    assert sum(1 for q in qs if q.get("expect_clarification")) == 2
    for q in qs:
        for repo in q.get("expected", []) if isinstance(q.get("expected"), list) else []:
            assert repo.count("/") == 1 and " " not in repo, (q["id"], repo)


def test_validate_catches_problems():
    bad = [{"id": "X1", "type": "fact", "repo": "a/b", "field": "nope", "expected": 1, "question": "q"},
           {"id": "X1", "type": "license", "use": "personal", "expected": "maybe", "question": "q"},
           {"id": "X3", "type": "wat", "question": "q"}, {"id": "X4", "type": "search", "question": "q", "expected": []}]
    problems = " | ".join(er.validate(bad))
    assert "duplicate id" in problems and "fact needs" in problems and "license needs" in problems
    assert "unknown type" in problems and "non-empty expected" in problems


def test_license_questions_run_offline_against_the_rule_engine():
    qs = [q for q in er.load_questions(QUESTIONS) if q["type"] == "license"]
    results = er.run_all(qs, post=lambda *a: pytest.fail("license questions must not touch the network"))
    wrong = [(r.id, r.question, r.expected, r.got) for r in results if not r.correct]
    assert wrong == []


def test_scoring_helpers():
    assert er.cost_usd(1_000_000, 500_000, 0.10, 0.40) == pytest.approx(0.30)
    assert er.percentile([], 95) == 0.0 and er.percentile([5], 95) == 5
    assert er.percentile(list(range(1, 101)), 50) == 50 and er.percentile(list(range(1, 101)), 95) == 95
    assert er.fact_matches("mit", "MIT") and not er.fact_matches(None, "MIT") and er.fact_matches(2011, 2011)
    assert er.fact_matches(True, True) and not er.fact_matches(False, True)
    meta = {"metadata": {"license": "MIT", "primary_language": "Go", "created_at": "2014-06-06T00:00:00Z", "is_archived": False}}
    assert [er.extract_fact(meta, f) for f in er.FACT_FIELDS] == ["MIT", "Go", 2014, False]
    assert er.extract_fact({"metadata": {}}, "created_year") is None
    h = er.usage_from_headers({"X-DevPulse-LLM-Calls": "3", "x-devpulse-input-tokens": "oops"})
    assert h["llm_calls"] == 3 and h["input_tokens"] == 0


def _poster(result_names, headers=None, status=200, extra=None):
    def post(path, body):
        data = {"results": [{"metadata": {"full_name": n}} for n in result_names], **(extra or {})}
        return er.Reply(status, data, headers or {}, 2.0)
    return post


def test_ranked_scoring_uses_top_k_and_reports_usage():
    q = {"id": "S1", "type": "search", "question": "q", "expected": ["a/b"]}
    hdr = {"X-DevPulse-LLM-Calls": "4", "X-DevPulse-Input-Tokens": "10000", "X-DevPulse-Output-Tokens": "2000", "X-DevPulse-GitHub-Calls": "80"}
    r = er.run_ranked(q, _poster(["x/1", "x/2", "A/B"], hdr), 3, 0.10, 0.40, False)
    assert r.correct and r.rank == 3 and r.seconds == 2.0 and r.cost_usd == pytest.approx(0.0018) and r.github_calls == 80
    assert not er.run_ranked(q, _poster(["x/1", "x/2", "A/B"]), 2, 0.1, 0.4, False).correct   # rank 3 misses top 2
    assert not er.run_ranked(q, _poster([]), 3, 0.1, 0.4, False).correct


def test_rate_limit_stops_the_run_with_a_clear_message():
    q = [{"id": "S1", "type": "search", "question": "q", "expected": ["a/b"]}]
    with pytest.raises(er.RateLimited, match="RATE_LIMIT_PER_HOUR=0"):
        er.run_all(q, _poster([], status=429, extra={"detail": "slow down"}))


def test_meter_is_shared_across_gathered_tasks_and_off_by_default():
    async def child(n):
        metering.record_github_call()
        metering.record_tokens(n, 1)

    async def run():
        metering.record_github_call()          # no meter started: must be a harmless no-op
        meter = metering.start()
        await asyncio.gather(*[child(10) for _ in range(5)])
        return meter

    m = asyncio.run(run())
    assert m.github_calls == 5 and m.input_tokens == 50 and m.output_tokens == 5


@pytest.mark.parametrize("provider,payload,expected", [
    ("gemini", {"candidates": [{"content": {"parts": [{"text": "{}"}]}}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30, "thoughtsTokenCount": 50}}, (120, 80)),
    ("ollama", {"message": {"content": "{}"}, "prompt_eval_count": 77, "eval_count": 9}, (77, 9)),
    ("gemini", {"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}, (0, 0)),   # provider omitted usage
])
def test_provider_usage_is_recorded(monkeypatch, provider, payload, expected):
    from app.config import get_settings
    from app.services import llm_report

    monkeypatch.setattr(get_settings(), "llm_provider", provider)
    monkeypatch.setattr(get_settings(), "gemini_api_key", "k")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(*a, **{**k, "transport": transport}))

    async def run():
        meter = metering.start()
        text = await llm_report.call_llm("sys", "user")
        return meter, text

    meter, text = asyncio.run(run())
    assert text == "{}" and meter.llm_calls == 1 and (meter.input_tokens, meter.output_tokens) == expected


def test_unreachable_server_stops_the_run_instead_of_logging_errors():
    def down(path, body):
        raise er.ServerUnreachable("connection refused")

    qs = [{"id": "S1", "type": "search", "question": "q", "expected": ["a/b"]}] * 3
    with pytest.raises(er.ServerUnreachable):
        er.run_all(qs, down)
