"""Per-request usage meter: LLM calls and tokens, GitHub API calls.

Used by the eval harness (opt in with the `X-DevPulse-Eval: 1` request header) to report what each
question cost. A ContextVar carries one Meter object through the request's async tasks, including
asyncio.gather children, because children copy the context but share the same Meter instance.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Optional


@dataclass
class Meter:
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    github_calls: int = 0


_current: ContextVar[Optional[Meter]] = ContextVar("devpulse_meter", default=None)


def start() -> Meter:
    meter = Meter()
    _current.set(meter)
    return meter


def record_llm_call() -> None:
    if (m := _current.get()) is not None:
        m.llm_calls += 1


def record_tokens(input_tokens: Optional[int], output_tokens: Optional[int]) -> None:
    if (m := _current.get()) is not None:
        m.input_tokens += int(input_tokens or 0)
        m.output_tokens += int(output_tokens or 0)


def record_github_call() -> None:
    if (m := _current.get()) is not None:
        m.github_calls += 1


HEADER_PREFIX = "X-DevPulse-"


def to_headers(meter: Meter) -> dict[str, str]:
    names = {"llm_calls": "LLM-Calls", "input_tokens": "Input-Tokens", "output_tokens": "Output-Tokens", "github_calls": "GitHub-Calls"}
    return {HEADER_PREFIX + names[k]: str(v) for k, v in asdict(meter).items()}
