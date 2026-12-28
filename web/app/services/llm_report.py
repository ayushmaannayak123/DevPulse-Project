from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

import httpx

from app import metering
from app.config import get_settings
from app.models.schemas import NarrativeReport, RepoMetadata, ScoreBreakdown

logger = logging.getLogger(__name__)

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
MAX_WAIT_SECONDS = 20.0  # longest pause for a per-minute limit before giving up


class LLMError(RuntimeError):
    """The provider could not answer. The message is safe to log: no key and no URL."""


SYSTEM_PROMPT = """You are an assistant that writes clear, honest, beginner-friendly \
summaries of GitHub repositories for developers deciding whether to use or contribute \
to them. You are given structured metadata and pre-computed scores (0-10) with reasons. \
Do not invent facts that aren't supported by the provided data. Be specific and concrete, \
not generic. If an "extra_context" field is present (setup analysis, vulnerable dependencies, \
privacy indicators, maintenance forecast), ground setup_notes and the advantages/disadvantages in it \
rather than guessing. Respond with ONLY a JSON object, no markdown fences, no preamble, matching \
exactly this shape:

{
  "executive_summary": "2-4 sentences, plain language",
  "advantages": ["short bullet", "short bullet", ...],
  "disadvantages": ["short bullet", "short bullet", ...],
  "setup_notes": "1-3 sentences on what a newcomer should expect when installing this",
  "recommendation": "1-2 sentences: who is this repo a good fit for, and who should look elsewhere"
}"""


_SCORE_KEYS = (
    "popularity", "documentation", "maintenance", "security",
    "setup_complexity", "project_quality", "privacy", "deployment_readiness",
)


def _compact_scores(scores: ScoreBreakdown) -> dict:
    out: dict = {"overall": scores.overall}
    for key in _SCORE_KEYS:
        cat = getattr(scores, key, None)
        if cat:
            out[cat.name] = {"score": cat.score, "reasons": cat.reasons}
    return out


def _build_user_prompt(metadata: RepoMetadata, scores: ScoreBreakdown, extra: dict | None = None) -> str:
    """Compact on purpose: no nulls, no whitespace, top languages only. Same information,
    noticeably fewer input tokens per call."""
    meta = metadata.model_dump(mode="json", exclude_none=True, exclude={"url", "default_branch", "size_kb"})
    meta["languages"] = dict(sorted(metadata.languages.items(), key=lambda kv: -kv[1])[:5])
    payload = {"metadata": meta, "scores": _compact_scores(scores)}
    if extra:
        payload["extra_context"] = extra
    return "Here is the repository data. Write the report as specified.\n\n" + json.dumps(
        payload, separators=(",", ":"), default=str
    )


def parse_json_text(raw_text: str) -> dict:
    """Extracts the JSON object from an LLM reply, tolerating code fences or stray prose."""
    cleaned = raw_text.strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise json.JSONDecodeError("No JSON object found in LLM reply", cleaned, 0)
    return json.loads(cleaned[start : end + 1])


def llm_configured() -> bool:
    s = get_settings()
    provider = s.llm_provider.lower()
    if provider == "anthropic":
        return bool(s.anthropic_api_key)
    if provider == "gemini":
        return bool(s.gemini_api_key)
    return provider == "ollama"


def _fallback_report(metadata: RepoMetadata, scores: ScoreBreakdown, reason: str) -> NarrativeReport:
    """Used when no LLM is configured, or the LLM call fails — keeps /analyze usable."""
    return NarrativeReport(
        ai_written=False,
        executive_summary=(
            f"{metadata.full_name} is a {metadata.primary_language or 'multi-language'} "
            f"project with {metadata.stars:,} stars. {reason}"
        ),
        advantages=[r for r in (scores.popularity.reasons + scores.documentation.reasons)][:3],
        disadvantages=[r for r in scores.security.reasons if "No" in r or "Stale" in r][:3],
        setup_notes="Not available without the AI step.",
        recommendation="See the verdict and scores.",
    )


async def _call_anthropic(system: str, user_prompt: str) -> str:
    from anthropic import AsyncAnthropic  # only needed for this provider

    settings = get_settings()
    client = AsyncAnthropic(api_key=settings.anthropic_api_key)
    response = await client.messages.create(
        model=settings.anthropic_model,
        max_tokens=8192,  # judging 8 repos or screening 30 needs far more than a short report
        temperature=0.2,
        system=system,
        messages=[{"role": "user", "content": user_prompt}],
    )
    usage = getattr(response, "usage", None)
    metering.record_tokens(getattr(usage, "input_tokens", 0), getattr(usage, "output_tokens", 0))
    return "".join(block.text for block in response.content if block.type == "text")


async def _call_ollama(system: str, user_prompt: str) -> str:
    """
    Calls a locally-running Ollama server. Requires `ollama serve` running and the
    model already pulled (e.g. `ollama pull llama3.1`). No API key needed.
    """
    settings = get_settings()
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(
            f"{settings.ollama_host}/api/chat",
            json={
                "model": settings.ollama_model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_prompt},
                ],
                "stream": False,
                "format": "json",
                "options": {"temperature": 0.2},
            },
        )
        resp.raise_for_status()
        data = resp.json()
        metering.record_tokens(data.get("prompt_eval_count"), data.get("eval_count"))
        return data["message"]["content"]


def _gemini_wait(resp: httpx.Response) -> float:
    """Seconds Gemini asks us to wait after a 429, or a short default."""
    try:
        for detail in resp.json()["error"].get("details", []):
            if "retryDelay" in detail:
                return float(detail["retryDelay"].rstrip("s"))
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    return 3.0


async def _ask_gemini(client: httpx.AsyncClient, model: str, body: dict) -> httpx.Response:
    # The key goes in a header, not the URL, because URLs end up in logs and error messages.
    return await client.post(GEMINI_URL.format(model=model), json=body,
                             headers={"x-goog-api-key": get_settings().gemini_api_key})


async def _call_gemini(system: str, user_prompt: str) -> str:
    """Asks the main model, then the fallback model if the main one is busy, over its limit or retired.
    The free plan has a low per-minute limit, so if both are over it, waits once and tries again."""
    settings = get_settings()
    models = list(dict.fromkeys(m for m in (settings.gemini_model, settings.gemini_fallback_model) if m))
    body = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {"response_mime_type": "application/json", "temperature": 0.2},
    }
    problem = "no Gemini model is set"
    async with httpx.AsyncClient(timeout=90.0) as client:
        for attempt in range(2):
            wait: Optional[float] = None
            for model in models:
                try:
                    resp = await _ask_gemini(client, model, body)
                except httpx.RequestError as e:
                    problem = f"could not reach Gemini ({type(e).__name__})"
                    continue
                if resp.status_code == 200:
                    return _gemini_text(resp.json())
                problem = f"Gemini answered {resp.status_code} for {model}"
                logger.warning(problem)
                if resp.status_code == 429:
                    asked = _gemini_wait(resp)
                    wait = asked if wait is None else min(asked, wait)
                elif resp.status_code >= 500:
                    wait = wait or 2.0
                elif resp.status_code != 404:  # a bad key or request fails the same way everywhere
                    raise LLMError(problem)
            if wait is None or attempt == 1 or wait > MAX_WAIT_SECONDS:
                break
            await asyncio.sleep(wait)
    raise LLMError(problem)


def _gemini_text(data: dict) -> str:
    usage = data.get("usageMetadata") or {}
    # Gemini bills "thinking" tokens as output, so they count toward cost too.
    metering.record_tokens(
        usage.get("promptTokenCount"),
        (usage.get("candidatesTokenCount") or 0) + (usage.get("thoughtsTokenCount") or 0),
    )
    candidates = data.get("candidates") or [{}]
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    if not text:
        raise LLMError(f"Gemini returned no text ({candidates[0].get('finishReason', 'blocked')})")
    return text


async def call_llm(system: str, user_prompt: str) -> str:
    """Sends a prompt to whichever provider LLM_PROVIDER selects and returns raw text."""
    provider = get_settings().llm_provider.lower()
    metering.record_llm_call()
    if provider == "anthropic":
        return await _call_anthropic(system, user_prompt)
    if provider == "ollama":
        return await _call_ollama(system, user_prompt)
    if provider == "gemini":
        return await _call_gemini(system, user_prompt)
    raise ValueError(f"Unknown LLM_PROVIDER '{provider}' — check your .env.")


async def generate_report(
    metadata: RepoMetadata, scores: ScoreBreakdown, extra: dict | None = None
) -> NarrativeReport:
    settings = get_settings()
    provider = settings.llm_provider.lower()
    user_prompt = _build_user_prompt(metadata, scores, extra)

    if provider == "anthropic" and not settings.anthropic_api_key:
        return _fallback_report(metadata, scores, "Set ANTHROPIC_API_KEY to enable AI summaries.")
    if provider == "gemini" and not settings.gemini_api_key:
        return _fallback_report(metadata, scores, "Set GEMINI_API_KEY to enable AI summaries.")
    if provider not in ("anthropic", "ollama", "gemini"):
        return _fallback_report(
            metadata, scores, f"Unknown LLM_PROVIDER '{provider}' — check your .env."
        )

    try:
        return NarrativeReport(**await call_llm_json(SYSTEM_PROMPT, user_prompt))
    except Exception as e:
        # The scores, dependencies and license never needed the AI, so show those rather than an error.
        # `ai_written` stays False, which keeps this version out of the cache.
        logger.warning("Report written without AI for %s: %s", metadata.full_name, type(e).__name__ if not isinstance(e, LLMError) else e)
        return _fallback_report(metadata, scores, "The AI summary is not available right now, so this shows the measured data only.")


async def call_llm_json(system: str, user_prompt: str, attempts: int = 2) -> dict:
    """Calls the LLM and parses a JSON object from the reply. If the reply isn't valid JSON,
    retries once with an explicit correction. Network/HTTP errors are not retried here."""
    last: json.JSONDecodeError | None = None
    for attempt in range(attempts):
        prompt = user_prompt if attempt == 0 else (
            user_prompt + "\n\nYour previous reply was not valid JSON. Reply with ONLY the JSON object, nothing else."
        )
        try:
            return parse_json_text(await call_llm(system, prompt))
        except json.JSONDecodeError as e:
            last = e
    raise last  # type: ignore[misc]
