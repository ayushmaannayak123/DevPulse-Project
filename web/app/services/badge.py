"""The README badge: a small SVG with the overall score."""
from __future__ import annotations

from typing import Optional

LABEL, LABEL_WIDTH, HEIGHT = "DevPulse", 66, 20
# White text needs at least 4.5:1 contrast on each of these.
GOOD, FAIR, POOR, UNKNOWN = "#14704a", "#7a5a00", "#9a4308", "#515b70"


def _colour(score: Optional[float]) -> str:
    if score is None:
        return UNKNOWN
    return GOOD if score >= 7 else FAIR if score >= 4 else POOR


def render_badge(score: Optional[float]) -> str:
    value = "not analyzed" if score is None else f"{score:g} / 10"
    value_width = 16 + round(6.6 * len(value))
    width = LABEL_WIDTH + value_width
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{HEIGHT}" role="img" aria-label="{LABEL}: {value}">'
        f"<title>{LABEL}: {value}</title>"
        f'<clipPath id="r"><rect width="{width}" height="{HEIGHT}" rx="4"/></clipPath>'
        f'<g clip-path="url(#r)"><rect width="{LABEL_WIDTH}" height="{HEIGHT}" fill="#172036"/>'
        f'<rect x="{LABEL_WIDTH}" width="{value_width}" height="{HEIGHT}" fill="{_colour(score)}"/></g>'
        f'<g fill="#fff" text-anchor="middle" font-family="Verdana,DejaVu Sans,sans-serif" font-size="11">'
        f'<text x="{LABEL_WIDTH / 2:g}" y="14">{LABEL}</text><text x="{LABEL_WIDTH + value_width / 2:g}" y="14">{value}</text></g></svg>'
    )
