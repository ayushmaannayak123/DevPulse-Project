"""Eval harness core: load questions, ask DevPulse, score each answer, report accuracy, cost and speed.

Everything here is transport-agnostic. The CLI (scripts/run_evals.py) plugs in an HTTP poster, and tests
plug in a fake, so the scoring logic is testable without a server, GitHub or an LLM.

A poster is any callable: post(path, body) -> Reply(status, json, headers, seconds).
"""
from __future__ import annotations

import csv
import io
import json
import math
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from app.services.eval_metrics import rank_of
from app.services.static_analysis import classify_license

TYPES = ("search", "alternatives", "fact", "license")
LICENSE_USES = {"personal": "personal", "commercial_closed_source": "commercial_closed_source",
                "open_source_derivative": "open_source_derivative"}
FACT_FIELDS = ("license", "language", "created_year", "archived")
# Gemini 3.8 Flash paid prices in USD per million tokens from January 2027. On the free plan you pay
# nothing, and the reported cost is what the run would cost on the paid plan.
DEFAULT_PRICE_IN, DEFAULT_PRICE_OUT = 1.50, 7.50


@dataclass
class Reply:
    status: int
    json: Any
    headers: dict
    seconds: float


Poster = Callable[[str, dict], Reply]


@dataclass
class Result:
    id: str
    type: str
    question: str
    correct: bool = False
    rank: Optional[int] = None
    expected: Any = None
    got: Any = None
    seconds: float = 0.0
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    github_calls: int = 0
    cost_usd: float = 0.0
    degraded: bool = False
    shared_with: int = 1        # fact questions about one repo share one analysis; cost and time are split
    error: str = ""


class RateLimited(RuntimeError):
    pass


class ServerUnreachable(RuntimeError):
    """The eval server is down or the address is wrong. Stops the run instead of logging 100 identical errors."""


# ----------------------------------------------------------------------------- questions
def load_questions(path: Path) -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))["questions"]


def validate(questions: list[dict]) -> list[str]:
    """Returns a list of problems (empty means the set is well formed)."""
    problems, seen = [], set()
    for q in questions:
        qid = q.get("id", "<missing id>")
        if qid in seen:
            problems.append(f"{qid}: duplicate id")
        seen.add(qid)
        t = q.get("type")
        if t not in TYPES:
            problems.append(f"{qid}: unknown type {t!r}")
            continue
        if not q.get("question"):
            problems.append(f"{qid}: missing question text")
        if t == "search":
            if q.get("expect_clarification"):
                continue
            if not q.get("expected"):
                problems.append(f"{qid}: search needs a non-empty expected list")
        elif t == "alternatives":
            if "/" not in q.get("repo", "") or not q.get("expected"):
                problems.append(f"{qid}: alternatives needs repo 'owner/name' and expected list")
        elif t == "fact":
            if "/" not in q.get("repo", "") or q.get("field") not in FACT_FIELDS or "expected" not in q:
                problems.append(f"{qid}: fact needs repo, field in {FACT_FIELDS} and expected")
        elif t == "license":
            if q.get("use") not in LICENSE_USES or q.get("expected") not in ("ok", "caution", "no", "unknown"):
                problems.append(f"{qid}: license needs use and expected in ok/caution/no/unknown")
    return problems


# ----------------------------------------------------------------------------- scoring
def cost_usd(input_tokens: int, output_tokens: int, price_in: float, price_out: float) -> float:
    return round(input_tokens / 1e6 * price_in + output_tokens / 1e6 * price_out, 6)


def percentile(values: list[float], p: float) -> float:
    """Nearest-rank percentile; 0.0 for an empty list."""
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil(p / 100 * len(ordered)) - 1))
    return ordered[k]


def usage_from_headers(headers: dict) -> dict:
    h = {k.lower(): v for k, v in headers.items()}

    def num(name: str) -> int:
        try:
            return int(h.get(name, 0))
        except (TypeError, ValueError):
            return 0

    return {"llm_calls": num("x-devpulse-llm-calls"), "input_tokens": num("x-devpulse-input-tokens"),
            "output_tokens": num("x-devpulse-output-tokens"), "github_calls": num("x-devpulse-github-calls")}


def extract_fact(analysis: dict, field_name: str) -> Any:
    meta = analysis.get("metadata", {})
    if field_name == "license":
        return meta.get("license")
    if field_name == "language":
        return meta.get("primary_language")
    if field_name == "created_year":
        created = meta.get("created_at") or ""
        return int(created[:4]) if created[:4].isdigit() else None
    if field_name == "archived":
        return bool(meta.get("is_archived"))
    raise ValueError(field_name)


def fact_matches(got: Any, expected: Any) -> bool:
    if isinstance(expected, str):
        return isinstance(got, str) and got.strip().lower() == expected.strip().lower()
    return got == expected


def _apply_usage(res: Result, reply: Reply, price_in: float, price_out: float, share: int = 1) -> None:
    u = usage_from_headers(reply.headers)
    res.llm_calls = u["llm_calls"]
    res.input_tokens, res.output_tokens, res.github_calls = u["input_tokens"], u["output_tokens"], u["github_calls"]
    res.seconds = reply.seconds
    res.cost_usd = cost_usd(res.input_tokens, res.output_tokens, price_in, price_out)


def _check_status(reply: Reply) -> None:
    if reply.status == 429:
        detail = reply.json.get("detail", "") if isinstance(reply.json, dict) else ""
        raise RateLimited(f"Server rate limit hit. For evals start the server with RATE_LIMIT_PER_HOUR=0. ({detail})")
    if reply.status >= 400:
        detail = reply.json.get("detail", "") if isinstance(reply.json, dict) else ""
        raise RuntimeError(f"HTTP {reply.status}: {detail}")


def run_ranked(q: dict, post: Poster, top_k: int, price_in: float, price_out: float, use_cache: bool) -> Result:
    """search and alternatives questions: an acceptable repo must appear in the top k."""
    res = Result(id=q["id"], type=q["type"], question=q["question"], expected=q.get("expected"))
    if q["type"] == "search":
        body: dict = {"query": q["question"], "limit": max(5, top_k), "force_refresh": not use_cache}
        if q.get("constraints"):
            body["constraints"] = q["constraints"]
        path = "/api/v1/search"
    else:
        body, path = {"repo": q["repo"], "limit": max(5, top_k)}, "/api/v1/alternatives"
    reply = post(path, body)
    _check_status(reply)
    _apply_usage(res, reply, price_in, price_out)
    data = reply.json
    res.degraded = bool(data.get("degraded"))
    names = [r["metadata"]["full_name"] for r in data.get("results", [])]
    res.got = names[:5]
    if q.get("expect_clarification"):
        res.got = data.get("clarifying_question") or names[:3]
        res.correct = bool(data.get("clarifying_question"))
        return res
    res.rank = rank_of(names, q["expected"])
    res.correct = res.rank is not None and res.rank <= top_k
    return res


def run_fact_group(qs: list[dict], post: Poster, price_in: float, price_out: float, use_cache: bool) -> list[Result]:
    """All fact questions about one repo are answered from a single /analyze call."""
    repo = qs[0]["repo"]
    results = [Result(id=q["id"], type="fact", question=q["question"], expected=q["expected"], shared_with=len(qs)) for q in qs]
    reply = post("/api/v1/analyze", {"repo": repo, "force_refresh": not use_cache})
    try:
        _check_status(reply)
    except RateLimited:
        raise
    except RuntimeError as e:
        for r in results:
            r.error = str(e)
        return results
    n = len(qs)
    for q, r in zip(qs, results):
        _apply_usage(r, reply, price_in, price_out)
        r.seconds, r.cost_usd = reply.seconds / n, r.cost_usd / n
        r.llm_calls, r.github_calls = r.llm_calls / n, r.github_calls / n
        r.input_tokens, r.output_tokens = round(r.input_tokens / n), round(r.output_tokens / n)
        r.got = extract_fact(reply.json, q["field"])
        r.correct = fact_matches(r.got, q["expected"])
    return results


def run_license(q: dict) -> Result:
    """Offline: no network, no LLM. Tests the rule engine directly."""
    res = Result(id=q["id"], type="license", question=q["question"], expected=q["expected"])
    t0 = time.perf_counter()
    res.got = classify_license(q["spdx"])[q["use"]]
    res.seconds = time.perf_counter() - t0
    res.correct = res.got == q["expected"]
    return res


def run_all(questions: list[dict], post: Poster, *, top_k: int = 3, price_in: float = DEFAULT_PRICE_IN,
            price_out: float = DEFAULT_PRICE_OUT, use_cache: bool = False,
            on_result: Optional[Callable[[Result], None]] = None) -> list[Result]:
    """Runs every question sequentially (so timings are not distorted by parallel load)."""
    emit = on_result or (lambda r: None)
    out: list[Result] = []
    fact_groups: dict[str, list[dict]] = defaultdict(list)
    for q in questions:
        if q["type"] == "fact":
            fact_groups[q["repo"]].append(q)
    done_groups: set[str] = set()
    for q in questions:
        try:
            if q["type"] in ("search", "alternatives"):
                batch = [run_ranked(q, post, top_k, price_in, price_out, use_cache)]
            elif q["type"] == "license":
                batch = [run_license(q)]
            else:
                if q["repo"] in done_groups:
                    continue
                done_groups.add(q["repo"])
                batch = run_fact_group(fact_groups[q["repo"]], post, price_in, price_out, use_cache)
        except (RateLimited, ServerUnreachable):
            raise
        except Exception as e:  # one bad question should not sink the run
            batch = [Result(id=q["id"], type=q["type"], question=q["question"], expected=q.get("expected"), error=str(e))]
        for r in batch:
            out.append(r)
            emit(r)
    out.sort(key=lambda r: r.id)
    return out


# ----------------------------------------------------------------------------- reporting
def _group_stats(rs: list[Result]) -> dict:
    n = len(rs)
    secs = [r.seconds for r in rs]
    stats = {
        "questions": n,
        "correct": sum(r.correct for r in rs),
        "accuracy": round(sum(r.correct for r in rs) / n, 3) if n else 0.0,
        "errors": sum(1 for r in rs if r.error),
        "avg_seconds": round(sum(secs) / n, 2) if n else 0.0,
        "p50_seconds": round(percentile(secs, 50), 2),
        "p95_seconds": round(percentile(secs, 95), 2),
        "total_cost_usd": round(sum(r.cost_usd for r in rs), 4),
        "avg_cost_usd": round(sum(r.cost_usd for r in rs) / n, 5) if n else 0.0,
        "avg_llm_calls": round(sum(r.llm_calls for r in rs) / n, 2) if n else 0.0,
        "avg_github_calls": round(sum(r.github_calls for r in rs) / n, 1) if n else 0.0,
        "total_input_tokens": sum(r.input_tokens for r in rs),
        "total_output_tokens": sum(r.output_tokens for r in rs),
    }
    if any(r.type in ("search", "alternatives") for r in rs):
        ranked = [r for r in rs if r.type in ("search", "alternatives") and r.expected]
        if ranked:
            def hit(k): return round(sum(1 for r in ranked if r.rank and r.rank <= k) / len(ranked), 3)
            stats.update({"hit@1": hit(1), "hit@3": hit(3), "hit@5": hit(5),
                          "mrr": round(sum(1 / r.rank for r in ranked if r.rank) / len(ranked), 3)})
    return stats


def summarize(results: list[Result]) -> dict:
    by_type = {t: _group_stats([r for r in results if r.type == t]) for t in TYPES if any(r.type == t for r in results)}
    return {"overall": _group_stats(results), "by_type": by_type}


def to_csv(results: list[Result]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "type", "question", "correct", "rank", "expected", "got", "seconds", "llm_calls", "input_tokens",
                "output_tokens", "cost_usd", "github_calls", "degraded", "shared_with", "error"])
    for r in results:
        w.writerow([r.id, r.type, r.question, int(r.correct), r.rank or "", json.dumps(r.expected, default=str),
                    json.dumps(r.got, default=str), round(r.seconds, 2), round(r.llm_calls, 2), r.input_tokens,
                    r.output_tokens, r.cost_usd, round(r.github_calls, 1), int(r.degraded), r.shared_with, r.error])
    return buf.getvalue()


def to_markdown(results: list[Result], summary: dict, meta: dict) -> str:
    o = summary["overall"]
    lines = [f"# DevPulse eval run, {meta.get('when', '')}", "",
             f"Questions: **{o['questions']}** · correct: **{o['correct']}** · accuracy: **{o['accuracy']:.1%}** · "
             f"errors: {o['errors']}", "",
             f"Cost: **${o['total_cost_usd']:.4f}** total (${o['avg_cost_usd']:.5f} per question) at "
             f"${meta.get('price_in')}/M input and ${meta.get('price_out')}/M output tokens · "
             f"speed: avg {o['avg_seconds']}s, p50 {o['p50_seconds']}s, p95 {o['p95_seconds']}s", "",
             "A ranked question (search, alternatives) counts as correct when an acceptable repo is in the "
             f"top {meta.get('top_k')}. Fact and license questions need an exact match.", "",
             "## By question type", "",
             "| Type | Qs | Accuracy | Avg s | p95 s | Avg cost | LLM calls | GitHub calls | Extra |",
             "|---|---|---|---|---|---|---|---|---|"]
    for t, s in summary["by_type"].items():
        extra = f"hit@1 {s['hit@1']:.0%}, hit@3 {s['hit@3']:.0%}, hit@5 {s['hit@5']:.0%}, MRR {s['mrr']}" if "mrr" in s else ""
        lines.append(f"| {t} | {s['questions']} | {s['accuracy']:.1%} | {s['avg_seconds']} | {s['p95_seconds']} | "
                     f"${s['avg_cost_usd']:.5f} | {s['avg_llm_calls']} | {s['avg_github_calls']} | {extra} |")
    wrong = [r for r in results if not r.correct]
    lines += ["", f"## Wrong or failed answers ({len(wrong)})", ""]
    if wrong:
        lines += ["| Id | Question | Expected | Got | Note |", "|---|---|---|---|---|"]
        for r in wrong:
            exp = json.dumps(r.expected, default=str)[:60]
            got = json.dumps(r.got, default=str)[:80]
            note = r.error[:80] or ("degraded" if r.degraded else (f"rank {r.rank}" if r.rank else "not found"))
            lines.append(f"| {r.id} | {r.question.replace('|', '/')} | {exp} | {got} | {note} |")
    else:
        lines.append("None.")
    lines += ["", "Cost and time for fact questions are split evenly across the questions that share one analysis.",
              "Per-question detail is in the matching .csv file."]
    return "\n".join(lines) + "\n"


def write_reports(results: list[Result], out_dir: Path, meta: dict) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    summary = summarize(results)
    paths = {"json": out_dir / f"run-{stamp}.json", "csv": out_dir / f"run-{stamp}.csv", "md": out_dir / f"run-{stamp}.md"}
    paths["json"].write_text(json.dumps({"meta": meta, "summary": summary, "results": [asdict(r) for r in results]},
                                        indent=1, default=str), encoding="utf-8")
    paths["csv"].write_text(to_csv(results), encoding="utf-8", newline="")
    paths["md"].write_text(to_markdown(results, summary, meta), encoding="utf-8")
    return paths
