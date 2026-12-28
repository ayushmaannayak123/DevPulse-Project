"""Run the DevPulse eval set against a running server and report accuracy, cost and speed per question.

    python scripts/run_evals.py --dry-run                      # check the question file, no server needed
    python scripts/run_evals.py --types license                # free and instant, tests the license rules
    python scripts/run_evals.py --types fact --limit 6         # a small paid sample
    python scripts/run_evals.py                                # all 100 questions

Start the server first with the rate limiter off, because a full run is many requests:
    PowerShell:  $env:RATE_LIMIT_PER_HOUR="0"; uvicorn app.main:app

Reports (.md, .csv, .json) are written to evals/results/.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.services import eval_runner as er  # noqa: E402


def make_poster(base: str, timeout: int, pause: float):
    asked_before = False

    def post(path: str, body: dict) -> er.Reply:
        nonlocal asked_before
        if asked_before and pause:
            time.sleep(pause)  # before the timer starts, so it does not count as DevPulse's speed
        asked_before = True
        req = urllib.request.Request(
            base.rstrip("/") + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "X-DevPulse-Eval": "1"})
        t0 = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data, status, headers = json.loads(r.read()), r.status, dict(r.headers.items())
        except urllib.error.HTTPError as e:
            try:
                data = json.loads(e.read())
            except Exception:
                data = {"detail": str(e)}
            status, headers = e.code, dict(e.headers.items())
        except urllib.error.URLError as e:
            raise er.ServerUnreachable(str(e.reason))
        return er.Reply(status, data, headers, time.perf_counter() - t0)
    return post


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--questions", default=str(ROOT / "evals" / "questions.json"))
    ap.add_argument("--types", nargs="+", choices=er.TYPES, help="only these question types")
    ap.add_argument("--only", help="only ids or questions containing this text (case-insensitive)")
    ap.add_argument("--limit", type=int, help="only the first N questions after filtering")
    ap.add_argument("--top-k", type=int, default=3, help="ranked questions count as correct if an acceptable repo is in the top K")
    ap.add_argument("--price-in", type=float, default=er.DEFAULT_PRICE_IN, help="USD per million input tokens")
    ap.add_argument("--price-out", type=float, default=er.DEFAULT_PRICE_OUT, help="USD per million output tokens")
    ap.add_argument("--use-cache", action="store_true", help="allow cached answers (cheaper, but cost and speed then understate reality)")
    ap.add_argument("--pause", type=float, default=15, help="seconds between questions, for the free plan's per-minute limits")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--out-dir", default=str(ROOT / "evals" / "results"))
    ap.add_argument("--dry-run", action="store_true", help="validate the question file and print counts, then stop")
    args = ap.parse_args()

    questions = er.load_questions(Path(args.questions))
    problems = er.validate(questions)
    if problems:
        print("Question file problems:\n  " + "\n  ".join(problems))
        return 2
    if args.types:
        questions = [q for q in questions if q["type"] in args.types]
    if args.only:
        needle = args.only.lower()
        questions = [q for q in questions if needle in q["id"].lower() or needle in q["question"].lower()]
    if args.limit:
        questions = questions[: args.limit]
    counts = {t: sum(q["type"] == t for q in questions) for t in er.TYPES}
    print(f"{len(questions)} questions: " + ", ".join(f"{n} {t}" for t, n in counts.items() if n))
    if args.dry_run or not questions:
        return 0

    def show(r: er.Result) -> None:
        mark = "ok  " if r.correct else "FAIL"
        extra = f"rank {r.rank}" if r.rank else (r.error[:60] if r.error else "")
        print(f"{mark} {r.id:<4} {r.seconds:6.1f}s ${r.cost_usd:.5f} {r.input_tokens + r.output_tokens:>6} tok  {r.question[:58]:<58} {extra}", flush=True)

    try:
        results = er.run_all(questions, make_poster(args.base, args.timeout, args.pause), top_k=args.top_k, price_in=args.price_in,
                             price_out=args.price_out, use_cache=args.use_cache, on_result=show)
    except er.RateLimited as e:
        print("\nStopped: " + str(e))
        return 3
    except er.ServerUnreachable as e:
        print(f"\nCould not reach the server at {args.base}: {e}. Is uvicorn running?")
        return 4

    meta = {"when": time.strftime("%Y-%m-%d %H:%M"), "base": args.base, "top_k": args.top_k,
            "price_in": args.price_in, "price_out": args.price_out, "use_cache": args.use_cache}
    paths = er.write_reports(results, Path(args.out_dir), meta)
    s = er.summarize(results)["overall"]
    print(f"\nAccuracy {s['accuracy']:.1%} ({s['correct']}/{s['questions']}) · cost ${s['total_cost_usd']:.4f} · "
          f"avg {s['avg_seconds']}s, p95 {s['p95_seconds']}s · errors {s['errors']}")
    for kind, path in paths.items():
        print(f"  {kind}: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
