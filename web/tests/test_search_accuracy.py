from types import SimpleNamespace as N

from app.services.eval_metrics import rank_of, summarize
from app.services.ranking import (
    blend, build_query, constraint_flags, merge_round_robin, select_finalists,
)
from app.services.static_analysis import evidence_in_corpus, os_mentions, readme_excerpt


def test_readme_excerpt_strips_noise():
    md = (
        "<!-- hidden -->\n<p align=\"center\"><img src=\"x.png\"></p>\n"
        "[![CI](https://ci/badge.svg)](https://ci)\n![logo](logo.png)\n"
        "# FooOCR\n\nFooOCR is a **fast** text recognition library. See [the docs](https://d).\n"
        "```bash\npip install fooocr\n```\n"
    )
    out = readme_excerpt(md)
    assert "FooOCR is a fast text recognition library. See the docs." in out
    assert "badge" not in out and "logo" not in out and "pip install" not in out and "<" not in out
    assert len(readme_excerpt("word " * 1000, 100)) == 100
    assert readme_excerpt("") == ""


def test_os_mentions():
    assert os_mentions("Works on Windows 11 and Ubuntu.") == ["windows", "linux"]
    assert os_mentions("brew install foo") == ["macos"]
    assert os_mentions("A pure python library.") == []


def test_evidence_verification():
    corpus = "FooOCR is a fast text recognition library for scanned PDFs."
    assert evidence_in_corpus("fast text recognition library", corpus)
    assert evidence_in_corpus("Fast, text-recognition library!", corpus)  # case/punctuation tolerant
    assert not evidence_in_corpus("blazing fast neural OCR engine", corpus)  # invented
    assert not evidence_in_corpus("text", corpus)  # too short to prove anything
    assert not evidence_in_corpus("", corpus)
    assert not evidence_in_corpus("recognition lib", "text recognition library")  # no partial-word matches


def test_blend_is_relevance_led():
    assert blend(10, 0) == 7.5 and blend(0, 10) == 2.5
    assert blend(9, 4) > blend(5, 10)  # strong fit + mediocre health beats weak fit + perfect health


def test_build_query_and_merge():
    q = build_query("ocr library", "python", 10)
    assert q == "ocr library language:python archived:false fork:false stars:>=10"
    assert "language:" not in build_query("ocr", None, 0) and "stars" not in build_query("ocr", None, 0)
    a = [{"full_name": "a/one"}, {"full_name": "a/two"}, {"full_name": "a/three"}]
    b = [{"full_name": "B/one"}, {"full_name": "a/ONE"}, {"full_name": "b/two"}]
    merged = merge_round_robin([a, b], exclude={"a/two"}, cap=10)
    assert [r["full_name"] for r in merged] == ["a/one", "B/one", "a/three", "b/two"]
    assert len(merge_round_robin([a, b], set(), 2)) == 2


def test_select_finalists():
    pool = [{"full_name": f"o/r{i}"} for i in range(6)]
    triage = {
        "o/r0": (2.0, "library"),   # weak
        "o/r1": (9.0, "library"),
        "o/r2": (8.0, "list"),      # awesome-list: dropped
        "o/r3": (7.0, "tutorial"),  # dropped
        "o/r4": (7.0, "tool"),
        "o/r5": (6.0, "library"),
    }
    got = [r["full_name"] for r in select_finalists(pool, triage, "library", 3)]
    assert got == ["o/r1", "o/r4", "o/r5"]
    learn = [r["full_name"] for r in select_finalists(pool, triage, "learning", 3)]
    assert learn == ["o/r1", "o/r2", "o/r3"]
    # no triage data: keep GitHub's own order
    assert [r["full_name"] for r in select_finalists(pool, {}, "any", 3)] == ["o/r0", "o/r1", "o/r2"]
    # too few strong matches: still return the best available instead of nothing
    weak = {p["full_name"]: (1.0, "library") for p in pool}
    assert len(select_finalists(pool, weak, "library", 2)) == 2


def test_constraint_flags():
    meta = N(license="GPL-3.0", description="Fast OCR with CUDA support", topics=["ocr"])
    c = N(intended_use="commercial_closed_source", avoid_gpu=True, os="Windows 11")
    flags, penalty = constraint_flags(meta, c, "Install on Linux or macOS with brew install foo.")
    assert penalty == 5.0 and len(flags) == 3
    assert any("blocks closed-source" in f for f in flags)
    assert any("GPU" in f for f in flags) and any("not windows" in f for f in flags)

    ok_meta = N(license="MIT", description="Pure python OCR", topics=[])
    assert constraint_flags(ok_meta, c, "Works on Windows.") == ([], 0.0)
    assert constraint_flags(ok_meta, None, "") == ([], 0.0)
    assert constraint_flags(ok_meta, c, "A pure library.") == ([], 0.0)  # no OS mentioned: no false alarm


def test_eval_metrics():
    assert rank_of(["x/y", "A/B", "c/d"], ["a/b"]) == 2
    assert rank_of(["x/y"], ["a/b"]) is None
    s = summarize([1, 3, None, 2])
    assert s == {"cases": 4, "hit@1": 0.25, "hit@3": 0.75, "hit@5": 0.75, "mrr": 0.458}
    assert summarize([])["cases"] == 0
