from __future__ import annotations

_CATS = ("popularity", "documentation", "maintenance", "security",
         "setup_complexity", "project_quality", "privacy", "deployment_readiness")


def _bullets(items) -> list[str]:
    return [f"- {x}" for x in items] or ["- None found."]


def analysis_to_markdown(a) -> str:
    """Renders a RepoAnalysisResponse (or any object with the same attributes) as Markdown."""
    m, r = a.metadata, a.report
    out = [
        f"# {m.full_name}", "",
        m.description or "", "",
        f"{m.url} | {m.stars:,} stars | {m.primary_language or 'n/a'} | {m.license or 'no license'}", "",
        f"## Overall score: {a.scores.overall}/10", "",
        "| Category | Score | Why |", "|---|---|---|",
    ]
    for key in _CATS:
        c = getattr(a.scores, key, None)
        if c:
            out.append(f"| {c.name} | {c.score} | {'; '.join(c.reasons).replace('|', '/')} |")
    out += ["", "## Summary", "", r.executive_summary, "", f"**Recommendation:** {r.recommendation}", "",
            "## Strengths", "", *_bullets(r.advantages), "", "## Weaknesses", "", *_bullets(r.disadvantages)]

    s = getattr(a, "setup", None)
    if s:
        out += ["", f"## Setup ({s.difficulty}" + (f", about {s.estimated_minutes} min)" if s.estimated_minutes else ")"), ""]
        if s.required_software:
            out += [f"Needs: {', '.join(s.required_software)}", ""]
        out += [f"{i}. {step}" for i, step in enumerate(s.install_steps, 1)]
        if s.common_errors:
            out += ["", "Likely snags:", *[f"- {e.error}. Fix: {e.fix}" for e in s.common_errors]]
    d = getattr(a, "dependencies", None)
    if d:
        out += ["", "## Dependencies", "", f"{d.total} found; {d.checked_for_vulnerabilities} checked against OSV.dev."]
        out += [f"- Known vulnerabilities: {v.name} {v.version} ({', '.join(v.ids)})" for v in d.vulnerable]
    p = getattr(a, "privacy", None)
    if p:
        out += ["", "## Privacy (heuristic)", "", *_bullets(p.indicators)]
    l = getattr(a, "license_guide", None)
    if l:
        out += ["", "## License", "", l.summary, "",
                f"Personal: {l.personal}; closed-source: {l.commercial_closed_source}; open-source: {l.open_source_derivative}.",
                f"_{l.disclaimer}_"]
    mt = getattr(a, "maintenance", None)
    if mt:
        out += ["", "## Maintenance", "", f"Forecast: {mt.forecast} ({mt.trend})" + (f"; bus factor {mt.bus_factor}" if mt.bus_factor else "")]
    return "\n".join(out) + "\n"
