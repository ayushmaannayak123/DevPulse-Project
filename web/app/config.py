from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Central app configuration, loaded from environment variables / .env file.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    github_token: str = ""
    log_level: str = "INFO"
    github_api_base: str = "https://api.github.com"

    # Cache and share links. A local file by default, so running it on a PC needs no database server.
    database_url: str = "sqlite+aiosqlite:///./devpulse.db"
    cache_ttl_hours: int = 12
    search_cache_ttl_hours: int = 6

    # Public deployment safety. Budget is in "cost units" per client per hour (search costs 5,
    # compare 4, analysis 3, the rest 1). 0 turns the limiter off.
    rate_limit_per_hour: int = 60
    # Same units, but for all visitors together per 24 hours, so a busy day cannot use up the free AI quota.
    daily_budget: int = 0
    trust_proxy: bool = False  # set true behind Render/Fly/nginx so the real client IP is used
    # Other websites allowed to call this API from a browser, comma separated. Empty means none, so a
    # stranger's page cannot spend this server's quota. DevPulse's own page does not need it.
    cors_origins: str = ""

    # Which LLM backend to use for the narrative report: "anthropic" | "ollama" | "gemini"
    llm_provider: str = "gemini"

    # Anthropic (cloud, needs API key)
    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-4-5"

    # Ollama (local, no API key — must be running on your machine)
    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "llama3.1"

    # Gemini (cloud, needs API key)
    gemini_api_key: str = ""
    # Google retires models about once a year. If both stop working, pick newer ones from
    # https://ai.google.dev/gemini-api/docs/deprecations and set these two variables.
    gemini_model: str = "gemini-3.8-flash"
    gemini_fallback_model: str = "gemini-3.5-flash-lite"


@lru_cache
def get_settings() -> Settings:
    return Settings()
