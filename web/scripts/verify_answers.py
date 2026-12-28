"""Check the answer key against live GitHub, so you can fix wrong or outdated answers.

    python scripts/verify_answers.py

It uses GITHUB_TOKEN from your .env (about 170 API calls). For fact questions it compares GitHub's
current value with the key. For search and alternatives it confirms every acceptable repo still exists
(renamed repos are fine, because GitHub redirects them). It never edits the file; you decide what to change.
"""
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.config import get_settings  # noqa: E402
from app.services import eval_runner as er  # noqa: E402

API = "https://api.github.com/repos/"


def get(repo: str, token: str):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "devpulse-verify"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urllib.request.urlopen(urllib.request.Request(API + repo, headers=headers), timeout=20) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"_status": e.code}


def main() -> int:
    token = get_settings().github_token
    if not token:
        print("No GITHUB_TOKEN in .env: unauthenticated calls allow only 60 per hour, so this will likely stop early.")
    questions = er.load_questions(ROOT / "evals" / "questions.json")
    cache: dict[str, dict] = {}

    def repo(name: str) -> dict:
        if name not in cache:
            cache[name] = get(name, token)
        return cache[name]

    wrong, missing = [], []
    for q in questions:
        if q["type"] == "fact":
            d = repo(q["repo"])
            if "_status" in d:
                missing.append((q["id"], q["repo"], d["_status"]))
                continue
            as_analysis = {"metadata": {"license": (d.get("license") or {}).get("spdx_id"), "primary_language": d.get("language"),
                                        "created_at": d.get("created_at"), "is_archived": d.get("archived")}}
            live = er.extract_fact(as_analysis, q["field"])
            if not er.fact_matches(live, q["expected"]):
                wrong.append((q["id"], q["question"], q["expected"], live))
        elif q["type"] in ("search", "alternatives"):
            for name in q.get("expected", []) + ([q["repo"]] if q["type"] == "alternatives" else []):
                status = repo(name).get("_status")
                if status:
                    missing.append((q["id"], name, status))
    print(f"Checked {len(cache)} repos.\n")
    print(f"Answers that disagree with GitHub today ({len(wrong)}):")
    for qid, text, exp, live in wrong:
        print(f"  {qid}: {text}  key={exp!r}  github={live!r}")
    print(f"\nRepos in the key that GitHub cannot find ({len(missing)}):")
    for qid, name, status in missing:
        print(f"  {qid}: {name} (HTTP {status})")
    print("\nA 403 here usually means a rate limit or a missing token. Edit evals/questions.json where you agree with GitHub.")
    return 1 if wrong or missing else 0


if __name__ == "__main__":
    sys.exit(main())
