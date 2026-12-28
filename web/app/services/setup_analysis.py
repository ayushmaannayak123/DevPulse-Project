from __future__ import annotations

import json
import logging
from typing import Optional

from app.models.schemas import SetupAnalysis
from app.services.llm_report import call_llm_json, llm_configured
from app.services.repo_content import RepoContent

logger = logging.getLogger(__name__)

SETUP_SYSTEM = """You are simulating a first-time installation of an open-source repository to \
tell a developer what they are getting into. You are given the README and root config files \
(package manifests, Dockerfile, compose file, .env.example) plus some detected signals.

Rules:
- Use ONLY what is in the provided files. Never invent commands, versions or services. If \
something is not stated, leave the field empty / null or write "unknown".
- install_steps must be real steps found in the README/config, in order, as short imperative lines.
- estimated_minutes is a rough estimate from the number and weight of the steps (null if unclear).
- common_errors: realistic failures a newcomer would hit GIVEN these specific requirements \
(e.g. missing Docker, wrong Python version, missing env var), each with a concrete fix.
- difficulty is one of: easy, moderate, hard, unknown.

Return ONLY a JSON object, no markdown, exactly this shape:
{"difficulty": "...", "estimated_minutes": 0, "required_software": ["..."], \
"external_services": ["..."], "env_vars": ["..."], "gpu_required": false, \
"os_support": ["..."], "install_steps": ["..."], \
"common_errors": [{"error": "...", "fix": "..."}], "challenges": ["..."]}"""

_SIGNAL_KEYS = (
    "has_dockerfile", "has_compose", "has_env_example", "has_lockfile", "install_scripts", "binary_files",
)


async def analyze_setup(content: RepoContent, frameworks: list[str]) -> Optional[SetupAnalysis]:
    if not llm_configured() or not (content.readme or content.files):
        return None
    payload = {
        "readme": content.readme[:10_000],
        "files": {path: text[:3_500] for path, text in content.files.items()},
        "signals": {k: content.signals.get(k) for k in _SIGNAL_KEYS},
        "frameworks": frameworks,
    }
    try:
        data = await call_llm_json(SETUP_SYSTEM, json.dumps(payload, separators=(",", ":")))
        data["difficulty"] = str(data.get("difficulty", "unknown")).lower()
        data["common_errors"] = [
            e for e in (data.get("common_errors") or [])
            if isinstance(e, dict) and "error" in e and "fix" in e
        ]
        data["grounded_in"] = (["README"] if content.readme else []) + list(content.files)
        return SetupAnalysis(**data)
    except Exception:
        logger.exception("Setup analysis failed")
        return None
