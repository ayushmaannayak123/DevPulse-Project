"""
Pure, dependency-free analysis helpers (no pydantic / network). Everything here is
deterministic so it can be unit-tested offline and every result can be explained.
"""
from __future__ import annotations

import json
import posixpath
import re
from dataclasses import dataclass
from typing import Optional

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    tomllib = None

MANIFEST_FILES = [
    "package.json", "requirements.txt", "pyproject.toml", "go.mod", "Cargo.toml",
    "Pipfile", "Dockerfile", "docker-compose.yml", "docker-compose.yaml", "compose.yaml",
    ".env.example", ".env.sample", "Makefile",
]
ENV_EXAMPLE_NAMES = {".env.example", ".env.sample", ".env.template"}
BINARY_EXTS = {".exe", ".dll", ".so", ".dylib", ".bin", ".jar", ".class", ".o", ".a", ".pyd", ".msi", ".apk"}
DEPLOY_FILES = {
    "procfile", "fly.toml", "render.yaml", "railway.json", "vercel.json", "netlify.toml",
    "app.yaml", "serverless.yml", "skaffold.yaml",
}
LOCKFILES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "pipfile.lock",
    "uv.lock", "go.sum", "cargo.lock",
}


# --------------------------------------------------------------------------- file tree
def analyze_tree(paths: list[str]) -> dict:
    lower = [p.lower() for p in paths]
    base = [posixpath.basename(p) for p in lower]

    def in_dir(names: set[str]) -> bool:
        return any(part in names for p in lower for part in p.split("/")[:-1])

    has_tests = in_dir({"test", "tests", "__tests__", "spec", "specs"}) or any(
        re.search(r"(^|/)(test_[^/]*\.py|[^/]*_test\.(py|go)|[^/]*\.(test|spec)\.[jt]sx?)$", p)
        for p in lower
    )
    return {
        "total_files": len(paths),
        "top_level_dirs": sorted({p.split("/")[0] for p in paths if "/" in p})[:25],
        "has_tests": has_tests,
        "has_docs_dir": in_dir({"docs", "doc", "documentation"}),
        "has_examples": in_dir({"examples", "example", "samples", "demo", "demos"}),
        "has_issue_templates": any(p.startswith(".github/issue_template") for p in lower),
        "has_pr_template": any("pull_request_template" in p for p in lower),
        "has_codeowners": any(b == "codeowners" for b in base),
        "has_dockerfile": any(b == "dockerfile" or b.startswith("dockerfile.") for b in base),
        "has_compose": any(
            b in {"docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"} for b in base
        ),
        "has_ci": any(
            p.startswith((".github/workflows/", ".circleci/")) or p in {".gitlab-ci.yml", ".travis.yml", "jenkinsfile"}
            for p in lower
        ),
        "has_deploy_config": any(
            b in DEPLOY_FILES or p.startswith(("k8s/", "kubernetes/", "helm/", "deploy/", "terraform/"))
            for p, b in zip(lower, base)
        ),
        "has_env_example": any(b in ENV_EXAMPLE_NAMES for b in base),
        "has_changelog": any(b.startswith(("changelog", "changes", "history")) for b in base),
        "has_lockfile": any(b in LOCKFILES for b in base),
        "binary_files": [p for p in paths if posixpath.splitext(p.lower())[1] in BINARY_EXTS][:10],
        "install_scripts": [
            p for p in paths if posixpath.basename(p.lower()) in {"install.sh", "setup.sh", "install.ps1", "get.sh"}
        ][:5],
    }


# --------------------------------------------------------------------------- dependencies
@dataclass(frozen=True)
class Dep:
    ecosystem: str
    name: str
    version: Optional[str] = None


_REQ_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9_.\-]*)\s*(?:\[[^\]]*\])?\s*(==|~=|>=|<=|!=|>|<)?\s*([0-9][A-Za-z0-9_.\-+!]*)?"
)


def _parse_requirement_line(line: str) -> Optional[Dep]:
    line = line.split("#", 1)[0].strip()
    if not line or line.startswith(("-", "git+")) or re.match(r"^https?://", line):
        return None
    m = _REQ_RE.match(line)
    if not m:
        return None
    name, op, ver = m.groups()
    return Dep("PyPI", name.lower(), ver if op == "==" else None)


def _parse_requirements_txt(text: str) -> list[Dep]:
    return [d for d in (_parse_requirement_line(l) for l in text.splitlines()) if d]


def _parse_package_json(text: str) -> list[Dep]:
    data = json.loads(text)
    out = []
    for name, spec in (data.get("dependencies") or {}).items():
        m = re.match(r"^[\^~=v\s]*([0-9]+(?:\.[0-9]+){0,2}(?:[-+][\w.]+)?)\s*$", str(spec))
        out.append(Dep("npm", name, m.group(1) if m else None))
    return out


def _clean_version(spec) -> Optional[str]:
    if isinstance(spec, dict):
        spec = spec.get("version")
    if not isinstance(spec, str):
        return None
    m = re.match(r"^[\^~=\s]*([0-9][\w.]*)$", spec)
    return m.group(1) if m else None


def _parse_pyproject(text: str) -> list[Dep]:
    if tomllib is None:
        return []
    data = tomllib.loads(text)
    out = [d for d in (_parse_requirement_line(i) for i in (data.get("project", {}).get("dependencies") or [])) if d]
    for name, spec in (data.get("tool", {}).get("poetry", {}).get("dependencies") or {}).items():
        if name.lower() != "python":
            out.append(Dep("PyPI", name.lower(), _clean_version(spec)))
    return out


def _parse_go_mod(text: str) -> list[Dep]:
    pattern = r"^\s*(?:require\s+)?([A-Za-z0-9._\-]+\.[A-Za-z0-9._\-/]+)\s+v([0-9][\w.\-+]*)"
    return [Dep("Go", m.group(1), m.group(2)) for m in re.finditer(pattern, text, re.M)]


def _parse_cargo(text: str) -> list[Dep]:
    if tomllib is None:
        return []
    data = tomllib.loads(text)
    return [Dep("crates.io", n, _clean_version(s)) for n, s in (data.get("dependencies") or {}).items()]


_PARSERS = {
    "package.json": _parse_package_json,
    "requirements.txt": _parse_requirements_txt,
    "pyproject.toml": _parse_pyproject,
    "go.mod": _parse_go_mod,
    "Cargo.toml": _parse_cargo,
}


def parse_dependencies(files: dict[str, str]) -> list[Dep]:
    """files: {path: text}. Unparseable manifests are skipped, never fatal."""
    seen: dict[tuple[str, str], Dep] = {}
    for path, text in files.items():
        parser = _PARSERS.get(posixpath.basename(path))
        if not parser:
            continue
        try:
            for dep in parser(text):
                seen.setdefault((dep.ecosystem, dep.name), dep)
        except Exception:
            continue
    return list(seen.values())


# --------------------------------------------------------------------------- frameworks / gpu / telemetry
FRAMEWORKS = {
    "fastapi": "FastAPI", "django": "Django", "flask": "Flask", "react": "React", "next": "Next.js",
    "vue": "Vue", "@angular/core": "Angular", "svelte": "Svelte", "express": "Express",
    "@nestjs/core": "NestJS", "torch": "PyTorch", "tensorflow": "TensorFlow", "keras": "Keras",
    "scikit-learn": "scikit-learn", "transformers": "Hugging Face Transformers", "langchain": "LangChain",
    "numpy": "NumPy", "pandas": "pandas", "jax": "JAX", "opencv-python": "OpenCV",
    "streamlit": "Streamlit", "gradio": "Gradio", "electron": "Electron", "tailwindcss": "Tailwind CSS",
    "gin-gonic/gin": "Gin", "actix-web": "Actix Web", "tokio": "Tokio", "rocket": "Rocket",
    "sqlalchemy": "SQLAlchemy", "pydantic": "Pydantic",
}


def detect_frameworks(deps: list[Dep]) -> list[str]:
    found = set()
    for d in deps:
        for key, label in FRAMEWORKS.items():
            if d.name == key or d.name.endswith("/" + key):
                found.add(label)
    return sorted(found)


GPU_PACKAGES = {
    "torch", "tensorflow", "tensorflow-gpu", "jax", "jaxlib", "cupy", "pycuda",
    "onnxruntime-gpu", "triton", "vllm", "bitsandbytes",
}


def mentions_gpu(deps: list[Dep], readme: str) -> bool:
    if any(d.name in GPU_PACKAGES or d.name.startswith("nvidia-") for d in deps):
        return True
    return bool(re.search(r"\b(cuda|nvidia gpu|gpu[- ]required|requires? a gpu)\b", readme or "", re.I))


TELEMETRY_PACKAGES = {
    "posthog", "posthog-js", "mixpanel", "mixpanel-browser", "@segment/analytics-next", "analytics-node",
    "segment-analytics-python", "amplitude-js", "@amplitude/analytics-browser", "sentry-sdk", "@sentry/node",
    "@sentry/browser", "@sentry/react", "ddtrace", "newrelic", "react-ga", "react-ga4",
    "@vercel/analytics", "plausible-tracker", "hotjar", "heap-api", "rudder-sdk-js", "logrocket",
}


def detect_telemetry(deps: list[Dep], readme: str) -> dict:
    indicators = []
    for d in deps:
        if d.name in TELEMETRY_PACKAGES or "telemetry" in d.name:
            indicators.append(f"Depends on {d.name} (analytics / telemetry / error-reporting SDK)")
    text = readme or ""
    if re.search(r"telemetry|usage statistics|phone[- ]home|anonymous (usage|analytics)|crash reports?", text, re.I):
        indicators.append("README mentions telemetry / usage reporting")
    opt_out = bool(
        re.search(r"opt[- ]?out|disable (telemetry|analytics|tracking)|do[_ -]not[_ -]track|telemetry[_ -]?(off|disabled)", text, re.I)
    )
    return {"indicators": indicators[:8], "opt_out_mentioned": opt_out}


def count_env_vars(text: str) -> int:
    return len(re.findall(r"^\s*(?:export\s+)?[A-Z][A-Z0-9_]*\s*=", text or "", re.M))


# --------------------------------------------------------------------------- licenses
_PERMISSIVE = {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "Unlicense", "0BSD", "CC0-1.0", "Zlib", "BSL-1.0"}
_WEAK = {"LGPL-2.1", "LGPL-3.0", "LGPL-2.1-only", "LGPL-3.0-only", "LGPL-2.1-or-later", "LGPL-3.0-or-later",
         "MPL-2.0", "EPL-1.0", "EPL-2.0", "CDDL-1.0"}
_STRONG = {"GPL-2.0", "GPL-3.0", "AGPL-3.0", "GPL-2.0-only", "GPL-3.0-only", "GPL-2.0-or-later",
           "GPL-3.0-or-later", "AGPL-3.0-only", "AGPL-3.0-or-later"}
DISCLAIMER = "Plain-language guide only, not legal advice. Read the actual license before relying on it."


def classify_license(spdx: Optional[str]) -> dict:
    """Verdict values: ok / caution / no / unknown."""
    def out(category, personal, commercial, oss, summary):
        return {"category": category, "personal": personal, "commercial_closed_source": commercial,
                "open_source_derivative": oss, "summary": summary, "disclaimer": DISCLAIMER}

    if spdx in _PERMISSIVE:
        return out("permissive", "ok", "ok", "ok",
                   "Permissive: use, modify and redistribute freely, including in closed-source products, keeping the notice.")
    if spdx in _WEAK:
        return out("weak-copyleft", "ok", "caution", "ok",
                   "Weak copyleft: fine to use as a library, but changes to the licensed code itself usually must be shared.")
    if spdx in _STRONG:
        return out("strong-copyleft", "ok", "no", "ok",
                   "Strong copyleft: distributing software that includes it generally requires releasing yours under the same license (AGPL extends this to network use).")
    if not spdx or spdx == "NOASSERTION":
        return out("none", "caution", "no", "no",
                   "No license detected: by default all rights are reserved, so you have no clear permission to use or copy it.")
    return out("other", "unknown", "unknown", "unknown",
               f"Non-standard license ({spdx}): read its terms before using it.")


# --------------------------------------------------------------------------- activity analytics
def maintenance_forecast(weekly: list[int]) -> tuple[str, str]:
    """(trend, forecast) from 52 weekly commit totals."""
    if not weekly or len(weekly) < 26:
        return "unknown", "Unknown"
    recent, prev = sum(weekly[-13:]), sum(weekly[-26:-13])
    ratio = recent / max(prev, 1)
    trend = "rising" if ratio > 1.2 else "declining" if ratio < 0.8 else "steady"
    if sum(weekly[-26:]) == 0:
        return trend, "Abandoned"
    if recent <= 1:
        return trend, "At Risk"
    if ratio < 0.6:
        return trend, "Slowing Down"
    if recent >= 26:
        return trend, "Very Active"
    if recent >= 6:
        return trend, "Stable"
    return trend, "Slowing Down"


def bus_factor(contributor_totals: list[int]) -> tuple[int, float]:
    """(people needed to cover 50% of commits, share of the top contributor)."""
    totals = sorted((t for t in contributor_totals if t > 0), reverse=True)
    grand = sum(totals)
    if not grand:
        return 0, 0.0
    running, count = 0, 0
    for t in totals:
        running += t
        count += 1
        if running / grand >= 0.5:
            break
    return count, round(totals[0] / grand, 2)


def tree_facts(items: list[dict]) -> dict:
    """Facts that previously cost 4 separate API calls (README size, CONTRIBUTING, SECURITY,
    CI), derived from the single git-tree response instead."""
    blobs = {i["path"]: i.get("size", 0) for i in items if i.get("type") == "blob"}
    lower = {p.lower(): p for p in blobs}
    readme = next((blobs[orig] for low, orig in lower.items() if re.fullmatch(r"readme(\.[a-z]+)?", low)), None)
    return {
        "readme_size": readme,
        "has_contributing": any(
            l in {"contributing.md", "contributing", "contributing.rst", ".github/contributing.md", "docs/contributing.md"}
            for l in lower
        ),
        "has_security": any(l in {"security.md", ".github/security.md", "docs/security.md"} for l in lower),
        "has_ci": analyze_tree(list(blobs))["has_ci"],
    }


# --------------------------------------------------------------------------- search accuracy helpers
def readme_excerpt(text: str, max_chars: int = 1200) -> str:
    """The README's opening, stripped of badges, images, HTML and code blocks, so the part
    handed to the LLM is the part that actually says what the project is."""
    t = text or ""
    t = re.sub(r"<!--.*?-->", " ", t, flags=re.S)
    t = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", " ", t)  # linked badges
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)  # images
    t = re.sub(r"<[^>]+>", " ", t)
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)  # links -> link text
    t = re.sub(r"[#>*`|]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()[:max_chars]


_OS_PATTERNS = {
    "windows": r"\bwindows\b|\bwin32\b|\bwin10\b|\bwin11\b",
    "linux": r"\blinux\b|\bubuntu\b|\bdebian\b",
    "macos": r"\bmac ?os\b|\bos ?x\b|\bdarwin\b|\bhomebrew\b|\bbrew install\b",
}


def os_mentions(text: str) -> list[str]:
    return [name for name, pat in _OS_PATTERNS.items() if re.search(pat, text or "", re.I)]


def normalize_text(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def evidence_in_corpus(evidence: str, corpus: str, min_words: int = 3) -> bool:
    """True if the quoted evidence really appears in the text the LLM was shown
    (ignoring case and punctuation). Guards against invented justifications."""
    e = normalize_text(evidence)
    if len(e.split()) < min_words:
        return False
    return f" {e} " in f" {normalize_text(corpus)} "
