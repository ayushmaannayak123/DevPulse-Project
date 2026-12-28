from app.services.static_analysis import (
    Dep, analyze_tree, bus_factor, classify_license, count_env_vars, detect_frameworks,
    detect_telemetry, maintenance_forecast, mentions_gpu, parse_dependencies,
)


def test_tree_signals():
    paths = [
        "README.md", "src/app.py", "tests/test_app.py", "docs/index.md", "examples/a.py",
        ".github/workflows/ci.yml", ".github/ISSUE_TEMPLATE/bug.md", "Dockerfile",
        "docker-compose.yml", ".env.example", "poetry.lock", "bin/tool.exe", "install.sh", "fly.toml",
    ]
    s = analyze_tree(paths)
    assert s["has_tests"] and s["has_docs_dir"] and s["has_examples"] and s["has_ci"]
    assert s["has_issue_templates"] and s["has_dockerfile"] and s["has_compose"]
    assert s["has_env_example"] and s["has_lockfile"] and s["has_deploy_config"]
    assert s["binary_files"] == ["bin/tool.exe"] and s["install_scripts"] == ["install.sh"]


def test_tree_signals_negative():
    s = analyze_tree(["README.md", "main.py"])
    assert not (s["has_tests"] or s["has_ci"] or s["has_dockerfile"] or s["binary_files"])


def test_requirements_and_package_json():
    deps = parse_dependencies({
        "requirements.txt": "fastapi==0.115.0\nuvicorn[standard]==0.30.6\nrequests>=2\n# c\n-r other.txt\n",
        "package.json": '{"dependencies": {"express": "^4.18.2", "react": ">=17 <19"}}',
    })
    by = {d.name: d for d in deps}
    assert by["fastapi"].version == "0.115.0" and by["uvicorn"].version == "0.30.6"
    assert by["requests"].version is None
    assert by["express"].ecosystem == "npm" and by["express"].version == "4.18.2"
    assert by["react"].version is None


def test_pyproject_go_cargo():
    deps = parse_dependencies({
        "pyproject.toml": '[project]\ndependencies = ["httpx==0.27.2", "pydantic>=2"]\n',
        "go.mod": "module x\n\ngo 1.21\n\nrequire (\n\tgithub.com/gin-gonic/gin v1.9.1\n)\n",
        "Cargo.toml": '[dependencies]\nserde = "1.0.100"\ntokio = { version = "1.30.0", features = ["full"] }\n',
    })
    by = {d.name: d for d in deps}
    assert by["httpx"].version == "0.27.2" and by["pydantic"].version is None
    assert by["github.com/gin-gonic/gin"].version == "1.9.1"
    assert by["serde"].version == "1.0.100" and by["tokio"].version == "1.30.0"


def test_bad_manifest_is_skipped():
    assert parse_dependencies({"package.json": "{not json"}) == []


def test_frameworks_gpu_telemetry():
    deps = [Dep("PyPI", "fastapi"), Dep("PyPI", "torch"), Dep("npm", "posthog-js"), Dep("Go", "github.com/gin-gonic/gin")]
    assert detect_frameworks(deps) == ["FastAPI", "Gin", "PyTorch"]
    assert mentions_gpu(deps, "") and not mentions_gpu([Dep("PyPI", "flask")], "plain CPU tool")
    t = detect_telemetry(deps, "We collect anonymous usage analytics. Set DO_NOT_TRACK to opt out.")
    assert len(t["indicators"]) == 2 and t["opt_out_mentioned"]
    assert detect_telemetry([], "A tiny tool.")["indicators"] == []


def test_env_var_count():
    assert count_env_vars("# c\nFOO=1\nexport BAR=2\nlower=3\n") == 2


def test_license_classification():
    assert classify_license("MIT")["commercial_closed_source"] == "ok"
    assert classify_license("GPL-3.0")["commercial_closed_source"] == "no"
    assert classify_license("MPL-2.0")["category"] == "weak-copyleft"
    assert classify_license(None)["category"] == "none"
    assert classify_license("Weird-1.0")["category"] == "other"


def test_forecast_and_bus_factor():
    assert maintenance_forecast([0] * 52)[1] == "Abandoned"
    assert maintenance_forecast([2] * 52)[1] == "Very Active"
    assert maintenance_forecast([5] * 39 + [0] * 13)[1] in {"At Risk", "Slowing Down"}
    assert maintenance_forecast([1, 2, 3])[1] == "Unknown"
    assert bus_factor([90, 5, 5]) == (1, 0.9)
    assert bus_factor([30, 30, 20, 20])[0] == 2
    assert bus_factor([]) == (0, 0.0)


def test_markdown_export():
    from types import SimpleNamespace as N
    from app.services.export import analysis_to_markdown

    cat = lambda n, s, r: N(name=n, score=s, reasons=r)
    a = N(
        metadata=N(full_name="o/r", description="d", url="https://github.com/o/r", stars=1200,
                   primary_language="Python", license="MIT"),
        scores=N(overall=7.5, popularity=cat("Popularity", 6.0, ["1,200 stars"]), documentation=None,
                 maintenance=cat("Maintenance", 8.0, ["a|b"]), security=None),
        report=N(executive_summary="Sum", recommendation="Use it", advantages=["fast"], disadvantages=[]),
    )
    md = analysis_to_markdown(a)
    assert md.startswith("# o/r") and "| Popularity | 6.0 | 1,200 stars |" in md
    assert "a/b" in md and "- None found." in md and "Overall score: 7.5/10" in md
