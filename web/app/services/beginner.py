from __future__ import annotations

import json

from app.models.schemas import BeginnerGuide, RepoAnalysisResponse
from app.services.llm_report import call_llm_json

BEGINNER_SYSTEM = """You explain open-source repositories to someone NEW to the technology. \
Use ONLY the analysis data provided; never invent commands, features or URLs. Use plain words and \
define any jargon the first time. In learn_first, list topics to search for (not links). \
Be honest if the repo is hard for beginners. Return ONLY a JSON object, no markdown:

{"what_it_does": "2-3 plain sentences", "who_its_for": "1 sentence", \
"difficulty_for_beginners": "easy|moderate|hard", "prerequisites": ["..."], "learn_first": ["..."], \
"steps": [{"title": "...", "explanation": "what to do and why, in plain words"}], \
"common_mistakes": ["..."], "verdict": "1-2 sentences: should a beginner start here?"}"""


async def generate_beginner_guide(a: RepoAnalysisResponse) -> BeginnerGuide:
    payload = {
        "repo": a.metadata.full_name, "description": a.metadata.description,
        "language": a.metadata.primary_language, "topics": a.metadata.topics[:8],
        "summary": a.report.executive_summary, "setup_notes": a.report.setup_notes,
        "weaknesses": a.report.disadvantages,
        "frameworks": a.content.frameworks if a.content else [],
        "setup": a.setup.model_dump(exclude={"grounded_in"}) if a.setup else None,
        "documentation_score": a.scores.documentation.score,
        "license": a.license_guide.summary if a.license_guide else None,
    }
    try:
        data = await call_llm_json(BEGINNER_SYSTEM, json.dumps(payload, separators=(",", ":"), default=str))
        data["steps"] = [
            s if isinstance(s, dict) else {"title": "Step", "explanation": str(s)}
            for s in (data.get("steps") or [])
        ]
        data["difficulty_for_beginners"] = str(data.get("difficulty_for_beginners", "unknown")).lower()
        return BeginnerGuide(repo=a.metadata.full_name, **data)
    except Exception as e:
        raise RuntimeError(f"Beginner guide generation failed: {e}") from e
