# DevPulse

Describe a problem in plain words and DevPulse finds the right GitHub repo. It searches GitHub, reads each
candidate's README and files, checks its own claims against the repo's text, and ranks results by fit and health.
It then goes deeper on any repo: setup walkthrough, dependency vulnerabilities, privacy signals, license guide,
maintenance forecast, how fast maintainers respond, OpenSSF Scorecard, and a plain verdict.

Web app at `/`, API docs at `/docs`.

## What it does

| Feature | Where |
|---|---|
| Problem-first search with evidence checking | `POST /api/v1/search` |
| Deep analysis (scores, setup, deps, privacy, license, forecast) | `POST /api/v1/analyze` |
| Maintainer response times (median PR and issue close time, merge rate) | in `/analyze` |
| OpenSSF Scorecard (when the repo has been scanned) | in `/analyze` |
| Verdict: Production-ready, Use with caution, Good for learning, Fine for experiments, Avoid | in `/analyze` |
| Compare 2 to 4 repos | `POST /api/v1/compare` |
| Alternatives to a repo | `POST /api/v1/alternatives` |
| Beginner guide | `POST /api/v1/beginner` |
| Markdown report download | `POST /api/v1/export` |
| Public share links for a search or analysis | `POST /api/v1/share`, `GET /api/v1/shared/{id}` |
| README badge with the overall score | `GET /api/v1/badge/{owner}/{name}.svg` |
| Saved repos, kept in the browser without an account | web app |
| Limits per visitor and per day for public hosting | `RATE_LIMIT_PER_HOUR`, `DAILY_BUDGET` |

Not built yet: percentile benchmarks against peer repos (needs a large reference set), community sentiment,
org analysis, accounts, background jobs, GitLab.

## Run it on Windows

Needs [Python](https://www.python.org/downloads/) 3.12 or newer. Nothing else to install: data goes into a local file.

1. Double-click `setup.bat`. It installs the packages and opens `.env` in Notepad.
2. Paste two free keys into `.env`, then save:
   - `GITHUB_TOKEN`: [create a fine-grained token](https://github.com/settings/personal-access-tokens/new) with
     **Public repositories** access and no extra permissions. Without it GitHub allows only 60 requests an hour.
   - `GEMINI_API_KEY`: create one in [Google AI Studio](https://aistudio.google.com/apikey). On the free plan Google may
     use what you send to improve its products. DevPulse sends public repo data and the search text.
3. Double-click `run.bat`. It opens http://127.0.0.1:8000 when the server is ready.

Without a Gemini key, scores, dependencies and licenses still work, but search cannot judge fit.

On macOS or Linux: `pip install -r requirements.txt`, `cp .env.example .env`, then `uvicorn app.main:app`.

## Put it online for free

Uses [Render](https://render.com) for the app and [Neon](https://neon.com) for the database. If either asks for a card,
stop there: nothing here needs one.

1. **Neon:** create a project, click **Connect** and copy the connection string.
2. **Render:** choose **New > Blueprint** and pick this repository. Paste the connection string as `DATABASE_URL`, plus the
   same `GITHUB_TOKEN` and `GEMINI_API_KEY`.
3. Open the address Render shows, and search for something to check that it works.

The app sleeps after 15 minutes without visitors, and the next visit takes about a minute to wake it. Before a demo, open it
once and run the searches you plan to show: saved answers appear at once and do not count against any limit.

A search costs 5 units, a comparison 4, and an analysis or beginner guide 3. `RATE_LIMIT_PER_HOUR` limits one visitor (people
on the same Wi-Fi can count as one) and `DAILY_BUDGET` limits everyone together. Both restart when the app does.

## Tests

```powershell
pip install -r requirements-dev.txt
pytest
```

GitHub and Gemini are replaced by canned replies, including the ways they fail: retired models, minute and daily limits,
blocked answers, renamed and private repos. A real run needs your keys: use the evals below.

## Endpoints

**1 · Problem-first search (the headline feature)**
- `POST /api/v1/search` — describe a problem; optional `constraints` (`language`, `os`, `avoid_gpu`,
  `intended_use`: personal / commercial_closed_source / open_source). Constraint checks that can be done
  deterministically (license vs. intended use, GPU mentions) lower a repo's score and are listed in
  `constraint_flags`; the rest are passed to the LLM fit-judge.
- `POST /api/v1/alternatives` — alternatives to a repo, using its description/topics as the "problem".

**2 · Deep repo analysis**
- `POST /api/v1/analyze` — reads the repo's real files (tree, README, manifests) and returns scores plus:
  setup walkthrough + installation simulator (`setup`), dependency vulnerabilities via OSV.dev
  (`dependencies`), telemetry/privacy indicators (`privacy`), plain-language license guide
  (`license_guide`), bus factor + maintenance forecast (`maintenance`), detected frameworks and
  file-structure signals (`content`).
- `POST /api/v1/compare` — 2-4 repos side by side, with a winner per category.

Score categories: Popularity, Documentation, Maintenance, Security, Setup Complexity (10 = easy),
Project Quality, Privacy, Deployment Readiness. The overall score re-weights over whichever categories
could be computed. Privacy and several signals are **heuristics** — they say so in the response.

## Search: describe a problem, get ranked repos

`POST /api/v1/search`

```json
{"query": "I need a lightweight library to extract text from scanned PDFs in Python", "limit": 5}
```

Pipeline (built for accuracy first, speed second):
1. **Understand.** The LLM restates your need, extracts keywords, topics, and constraints. If the request is too vague, it returns a `clarifying_question` instead of guessing.
2. **Recall.** Several GitHub searches (keywords, a stars-sorted pass, `topic:` queries) build a pool of up to 30 candidates. A stars floor is dropped automatically if the pool is too small.
3. **Triage.** One LLM call picks the finalists (up to 8) from names and descriptions.
4. **Read.** The README of each finalist is fetched and judged against your problem. Every claim comes with a quote ("evidence"), and the server checks that the quote really appears in the repo's text. Unverifiable claims lower the fit score by 25% and are marked "Not found in its text".
5. **Rank.** `final = 0.75 * fit + 0.25 * quality`, minus penalties for constraint conflicts (license vs your use, GPU needed, wrong OS). Matches with fit below 3 are hidden whenever better ones exist.

Notes:
- Each uncached repo costs about 8 GitHub core calls (5000/hr with a token). Only the search queries use the stricter Search API (30/min).
- A search takes roughly 30 to 90 seconds because it reads READMEs. Results are cached for 6 hours.
- If the LLM is unavailable the response is flagged `degraded`, warns you, and is never cached.
- Response fields worth reading: `understood_as`, `pool_size`, `analyzed`, `hidden_low_relevance`, and per result `confidence`, `evidence`, `evidence_verified`.

### Evals: accuracy, cost and speed per question

`evals/questions.json` holds 100 questions with known answers:

| Type | Count | Question | Counts as correct when |
|---|---|---|---|
| search | 30 | "self hosted password manager" (28 problems, plus 2 vague ones that should trigger a clarifying question) | an acceptable repo is in the top 3 (or DevPulse asks to clarify) |
| alternatives | 15 | "What are good alternatives to webpack/webpack?" | an acceptable alternative is in the top 3 |
| fact | 40 | "What license does facebook/react use?" (license, language, creation year, archived) | exact match with DevPulse's analysis |
| license | 15 | "Can I use GPL-3.0 code in a closed-source commercial product?" | ok / caution / no / unknown matches the key |

Each question reports **accuracy**, **cost** (LLM tokens times your price per million tokens, plus GitHub call count) and **speed** (seconds). The summary adds hit@1/3/5, MRR, average, p50 and p95 per type.

Run it on Windows PowerShell, from the project folder:

```powershell
# 1. Start the server with the rate limiter off (a full run makes many requests)
.venv\Scripts\activate; $env:RATE_LIMIT_PER_HOUR="0"; uvicorn app.main:app

# 2. In a second window:
.venv\Scripts\activate
python scripts/run_evals.py --dry-run                 # checks the question file, free
python scripts/run_evals.py --types license           # free and instant
python scripts/run_evals.py --types fact --limit 6    # small sample, shows tokens per question
python scripts/run_evals.py --types search alternatives
python scripts/run_evals.py --types fact
```

Reports land in `evals/results/` as `.md` (summary and every wrong answer), `.csv` (one row per question) and `.json`. `--pause` sets the seconds between questions (15 by default, for the free plan's per-minute limits). Use `--price-in` and `--price-out` for your model's price (defaults are Gemini 3.8 Flash's paid prices from January 2027, so check them; the free plan costs nothing), `--top-k` to change the pass bar, `--only text` to pick questions, and `--use-cache` to skip forced refreshes (cheaper, but then cost and speed are understated).

Things to know:
- **Verify the key first.** The answers are written from general knowledge and facts drift (licenses change, repos get renamed). Run `python scripts/verify_answers.py` (about 170 GitHub calls) to see which answers disagree with GitHub today, then edit `questions.json` where you agree with GitHub. The expected repo lists are judgment calls, so a miss can be a good answer that is not on the list.
- **GitHub quota.** A search reads several READMEs and can use dozens of core API calls, and the Search API allows 30 requests per minute, so run in batches as above. The report shows GitHub calls per question.
- **Every non-cached question calls your LLM**, so a full run uses a good part of the free plan's daily quota. Fact questions about the same repo share one analysis, so its cost and time are split evenly between them.
- **Cost counting** works for Gemini, Anthropic and Ollama. It uses the token counts the provider returns, and adds Gemini "thinking" tokens as output.
- **The license questions are a regression test** for the rule engine, so a perfect score there is expected. Search and alternatives are the numbers that matter.

## How it stays fast and cheap

| What | Before | Now |
|---|---|---|
| GitHub calls per repo (metadata) | 12, four of them on the 30/min Search API | 8, all on the 5000/hr core API |
| README size, CONTRIBUTING, SECURITY, CI | 4 separate calls | read from the single git-tree call |
| Deep analysis after a search | re-fetched everything | reuses the tree/metadata fetched moments ago (10 min in-memory cache) |
| Repeat searches and alternatives | full pipeline every time | cached in the database for `SEARCH_CACHE_TTL_HOURS` (default 6); degraded or empty results are never cached |
| Search-result cache lookups | one query per repo | one batched query |
| `/compare` | repos analyzed one after another | analyzed in parallel |
| HTTP connections to GitHub | new client per analysis | one pooled client, reused for the whole process |
| LLM prompts | pretty-printed JSON with nulls | compact JSON, no nulls, top 5 languages |
| LLM output | default temperature | temperature 0.2 on every provider, for steadier JSON |
| Responses | uncompressed | gzip |

Pass `"force_refresh": true` to `/search` or `/analyze` to bypass a cache.

**Database URLs:** paste the string your host gives you as is. `postgres://`, `postgresql://`,
`sslmode=require` and `channel_binding=...` (Neon, Supabase, Render) are converted for the async driver
automatically.

## Project structure

```
app/
  main.py                    # FastAPI app + CORS + DB init on startup
  config.py                  # env-based settings
  db.py                      # async SQLAlchemy engine/session
  ratelimit.py               # per-visitor and daily limits, charged only for work the cache cannot answer
  api/routes.py              # search, analyze, compare, alternatives, beginner, export, share
  metering.py                # per-request LLM token and GitHub call counter (for evals)
  static/index.html          # the accessible single-page web app
  models/
    schemas.py               # Pydantic models (request/response shapes)
    db_models.py              # SQLAlchemy ORM model (cache table)
  services/
    github_client.py         # low-level async GitHub REST API wrapper
    repo_fetcher.py           # fans out concurrent GitHub calls -> RepoMetadata
    scoring.py                # rule-based, explainable 0-10 scores
    llm_report.py             # pluggable LLM call (anthropic/ollama/gemini) -> narrative report
    badge.py                  # the README badge
    cache.py                  # Postgres cache read/write with TTL
    search.py                 # problem -> queries -> candidates -> scores -> fit ranking
    insights.py               # response times, OpenSSF Scorecard, verdict
    eval_runner.py            # eval scoring, cost and speed reporting
evals/questions.json         # the 100 questions with known answers
scripts/run_evals.py         # run the evals; scripts/verify_answers.py checks the key against GitHub
```

## Design notes

- **Scoring is rule-based, not LLM-based.** Cheaper, deterministic, and each score comes with
  concrete reasons pulled straight from the data (feature #4, Explainable Scoring). The LLM is
  reserved for the parts that actually need natural language: summarizing, weighing tradeoffs,
  writing for a beginner audience.
- **GitHub calls run concurrently** (`asyncio.gather` in `repo_fetcher.py`) since they're
  independent — analyzing one repo is ~8 API calls and this keeps latency down.
- **Contributor/release counts** are read cheaply from the pagination `Link` header's last-page
  number instead of pulling every page.
- **Issue vs. PR counts** use the Search API with `type:issue` / `type:pr` since GitHub's
  `open_issues_count` field on the repo object conflates issues and PRs together.

## If the AI step stops working

DevPulse asks `GEMINI_MODEL` first and `GEMINI_FALLBACK_MODEL` if that one is busy, over its limit or retired. If both fail, a
report still shows everything that was measured and says the AI summary is missing. Google retires models about once a year:
pick newer ones from [its list](https://ai.google.dev/gemini-api/docs/deprecations) and set the two variables.

To use another provider, set `LLM_PROVIDER` to `anthropic` (paid, needs `ANTHROPIC_API_KEY`) or `ollama` (free and local, but
less reliable, and it cannot run on Render's free plan).

## Accessibility

Built for WCAG 2.2 AA: full keyboard use, visible focus, a skip link, labelled controls, a live status region, score bars with
text alternatives, light and dark themes, and no sideways scrolling on phones.
