from types import SimpleNamespace as NS

import httpx
import pytest

from app.ratelimit import SlidingWindowLimiter
from app.services import insights
from app.services.insights import describe_hours, recommend, response_stats


def test_limiter_budget_window_and_rejections_not_counted():
    lim = SlidingWindowLimiter(budget=10, window_seconds=100)
    assert lim.check("a", 5, now=0) == (True, 0)
    assert lim.check("a", 5, now=10) == (True, 0)
    ok, retry = lim.check("a", 1, now=20)
    assert not ok and 80 <= retry <= 90                 # oldest hit expires at t=100
    assert lim.check("b", 5, now=20)[0]                 # other clients are independent
    assert lim.check("a", 5, now=101)[0]                # window slid, first 5 expired
    assert SlidingWindowLimiter(0).check("x", 99)[0]    # 0 disables


def test_limiter_prunes_idle_keys():
    lim = SlidingWindowLimiter(budget=5, window_seconds=10, max_keys=3)
    for i in range(6):
        lim.check(f"k{i}", 1, now=0)
    lim.check("late", 1, now=50)
    assert len(lim._hits) <= 2


def _items(hours, merged=True):
    return [{"created_at": "2026-01-01T00:00:00Z", "closed_at": f"2026-01-01T{h:02d}:00:00Z",
             "merged_at": "x" if merged else None} for h in hours]


def test_response_stats_median_and_merge_rate():
    prs = _items([1, 2, 3, 4, 5, 6])
    prs[0]["merged_at"] = None
    r = response_stats(prs, _items([10, 10, 10, 10, 10]))
    assert r.median_pr_close_hours == 3.5 and r.median_issue_close_hours == 10.0
    assert r.pr_merge_rate == pytest.approx(0.83, abs=0.01) and r.sample_prs == 6


def test_response_stats_refuses_tiny_samples_and_bad_dates():
    r = response_stats(_items([1, 2]), [{"created_at": "nope", "closed_at": None}])
    assert r.median_pr_close_hours is None and r.median_issue_close_hours is None and r.pr_merge_rate is None
    backwards = [{"created_at": "2026-01-02T00:00:00Z", "closed_at": "2026-01-01T00:00:00Z"}] * 6
    assert response_stats(backwards, []).sample_prs == 0


def test_describe_hours():
    assert describe_hours(None) == "not enough data"
    assert describe_hours(0.4) == "under an hour" and describe_hours(5) == "about 5 hours"
    assert describe_hours(96) == "about 4 days"


def _scores(overall=8, maint=8, docs=8, sec=8, pop=8):
    c = lambda v: NS(score=v)
    return NS(overall=overall, maintenance=c(maint), documentation=c(docs), security=c(sec), popularity=c(pop))


def test_recommend_labels():
    assert recommend(_scores(), "Very Active", 0, True, 8).label == "Production-ready"
    r = recommend(_scores(), "Stable", 2, True, 8)
    assert r.label == "Use with caution" and "2 dependencies" in r.reasons[0]
    assert recommend(_scores(), "Abandoned", 0, True).label == "Avoid for new projects"
    assert recommend(_scores(), "Stable", 0, False).label == "Avoid for new projects"   # no license
    assert recommend(_scores(overall=6.5, maint=5, docs=8), "Stable", 0, True, 8).label == "Good for learning and prototypes"
    assert recommend(_scores(overall=6, maint=5, docs=5), "Stable", 0, True, 5).label == "Fine for experiments"
    assert "beginners" in recommend(_scores(), "Stable", 0, True, 8).best_for


def test_scorecard_parsing_and_failure():
    import asyncio
    asyncio.run(_scorecard_cases())


async def _scorecard_cases():
    payload = {"score": 6.3, "date": "2026-11-01T00:00:00Z", "checks": [
        {"name": "Code-Review", "score": 9, "reason": "ok"}, {"name": "Fuzzing", "score": -1, "reason": "n/a"}]}

    def handler(request):
        return httpx.Response(200, json=payload) if "good" in request.url.path else httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        ok = await insights.fetch_scorecard("o", "good", client=c)
        assert ok.score == 6.3 and ok.date == "2026-11-01" and [x.name for x in ok.checks] == ["Code-Review"]
        assert await insights.fetch_scorecard("o", "missing", client=c) is None

    def broken(request):
        raise httpx.ConnectError("down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(broken)) as c:
        assert await insights.fetch_scorecard("o", "good", client=c) is None
