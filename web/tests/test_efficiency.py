from app.services.static_analysis import tree_facts
from app.utils import TTLCache, normalize_database_url, search_cache_key


def test_tree_facts_replaces_four_api_calls():
    items = [
        {"path": "README.md", "type": "blob", "size": 4200},
        {"path": ".github/CONTRIBUTING.md", "type": "blob", "size": 10},
        {"path": "SECURITY.md", "type": "blob", "size": 10},
        {"path": ".github/workflows/ci.yml", "type": "blob", "size": 10},
        {"path": "src", "type": "tree"},
    ]
    f = tree_facts(items)
    assert f == {"readme_size": 4200, "has_contributing": True, "has_security": True, "has_ci": True}
    empty = tree_facts([])
    assert empty["readme_size"] is None and not (empty["has_ci"] or empty["has_security"])


def test_tree_facts_readme_variants():
    assert tree_facts([{"path": "readme.rst", "type": "blob", "size": 5}])["readme_size"] == 5
    assert tree_facts([{"path": "docs/README.md", "type": "blob", "size": 5}])["readme_size"] is None


def test_database_url_normalization():
    neon = "postgresql://u:p@ep-x.neon.tech/db?sslmode=require&channel_binding=require"
    assert normalize_database_url(neon) == "postgresql+asyncpg://u:p@ep-x.neon.tech/db?ssl=require"
    assert normalize_database_url("postgres://u:p@h/db") == "postgresql+asyncpg://u:p@h/db"
    local = "postgresql+asyncpg://postgres:postgres@localhost:5432/devpulse"
    assert normalize_database_url(local) == local
    assert normalize_database_url("sqlite+aiosqlite:///./test.db") == "sqlite+aiosqlite:///./test.db"
    assert normalize_database_url("postgresql://u:p@h/db?sslmode=require&channel_binding=require") == "postgresql+asyncpg://u:p@h/db?ssl=require"
    assert normalize_database_url("postgresql://u:p@h/db?channel_binding=require") == "postgresql+asyncpg://u:p@h/db"


def test_search_cache_key_is_stable():
    a = search_cache_key("  OCR   library ", 5, {"language": "python", "os": "windows"}, [])
    b = search_cache_key("ocr library", 5, {"os": "windows", "language": "python"}, [])
    assert a == b and len(a) == 64
    assert a != search_cache_key("ocr library", 8, {"os": "windows", "language": "python"}, [])
    assert a != search_cache_key("ocr library", 5, None, [])
    assert search_cache_key("x", 5, None, ["B/b", "a/a"]) == search_cache_key("x", 5, None, ["a/a", "b/b"])


def test_ttl_cache_expiry_and_lru():
    now = [0.0]
    c = TTLCache(ttl_seconds=10, max_items=2, clock=lambda: now[0])
    c.set("a", 1); c.set("b", 2)
    assert c.get("a") == 1           # touches a -> b is now least recently used
    c.set("c", 3)
    assert c.get("b") is None and c.get("a") == 1 and c.get("c") == 3
    now[0] = 11.0
    assert c.get("a") is None and c.get("c") is None
