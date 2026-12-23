from __future__ import annotations

from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    log_level: str = "INFO"
    enable_eval_hooks: bool = True
    enable_mock_provider: bool = False
    admin_secret: str = "tomato-admin-dev-secret-change-me"

    database_url: str = ""
    redis_url: str = ""

    groq_api_key: str = ""
    gemini_api_key: str = ""
    openrouter_api_key: str = ""

    provider_timeout_seconds: float = 20.0
    circuit_breaker_threshold: int = 5
    circuit_breaker_cooldown_seconds: int = 30

    embedding_mode: str = "gemini"  # gemini | local
    default_cache_threshold: float = 0.88
    default_cache_ttl_seconds: int = 3600


# INR pricing per 1M tokens (approx USD * 85 INR/USD) for accurate cost accounting.
MODEL_PRICING_INR_PER_1M: dict[str, tuple[float, float]] = {
    # (input_inr_per_1m, output_inr_per_1m)
    "openai/gpt-oss-20b": (6.38, 25.50),
    "openai/gpt-oss-120b": (12.75, 51.00),
    "qwen/qwen3.8-27b": (17.00, 51.00),
    "gemini-3.5-flash-lite": (8.50, 34.00),
    "gemini-3-flash-preview": (12.75, 51.00),
    "gemini-flash-latest": (12.75, 51.00),
    "mock-fast": (1.00, 2.00),
}

PROVIDER_BASE_URLS: dict[str, str] = {
    "groq": "https://api.groq.com/openai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}

KNOWN_MODEL_PROVIDERS: dict[str, str] = {
    "openai/gpt-oss-20b": "groq",
    "openai/gpt-oss-120b": "groq",
    "qwen/qwen3.8-27b": "groq",
    "gemini-3.5-flash-lite": "gemini",
    "gemini-3-flash-preview": "gemini",
    "gemini-flash-latest": "gemini",
}

ROUTING_POLICIES: dict[str, list[tuple[str, str]]] = {
    "fastest": [
        ("groq", "openai/gpt-oss-20b"),
        ("gemini", "gemini-3.5-flash-lite"),
        ("groq", "openai/gpt-oss-120b"),
    ],
    "cheapest": [
        ("groq", "openai/gpt-oss-20b"),
        ("gemini", "gemini-3.5-flash-lite"),
    ],
    "best_quality": [
        ("groq", "openai/gpt-oss-120b"),
        ("gemini", "gemini-3-flash-preview"),
        ("gemini", "gemini-3.5-flash-lite"),
    ],
}


def compute_cost_inr(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_rate, out_rate = MODEL_PRICING_INR_PER_1M.get(model, (15.0, 45.0))
    cost = (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0
    return round(cost, 6)


@lru_cache
def get_settings() -> Settings:
    return Settings()
