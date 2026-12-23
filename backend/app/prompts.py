from __future__ import annotations

import json
import re
from typing import Any

from app.redis_client import RedisManager

_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


def render_prompt_template(template: str, variables: dict[str, Any] | None = None) -> str:
    vars_map = variables or {}

    def _repl(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(vars_map.get(key, match.group(0)))

    return _VAR_RE.sub(_repl, template)


async def get_prompt_cached(
    store: Any, redis: RedisManager, slug: str, version: int | None = None
) -> dict[str, Any] | None:
    cache_key = f"prompt:{slug}:{version or 'active'}"
    cached = await redis.client.get(cache_key)
    if cached:
        return json.loads(cached)

    prompt = await store.get_prompt(slug, version=version)
    if prompt:
        await redis.client.set(cache_key, json.dumps(prompt), ex=60)
    return prompt


async def invalidate_prompt_cache(redis: RedisManager, slug: str) -> None:
    await redis.client.delete(f"prompt:{slug}:active")
