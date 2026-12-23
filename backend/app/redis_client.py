from __future__ import annotations

import json
import time
from typing import Any

import fakeredis.aioredis as fake_aioredis
import redis.asyncio as aioredis


class RedisManager:
    """Unified async Redis wrapper supporting rate limiting, circuit breaker, L1 cache, and Streams."""

    def __init__(self, redis_url: str = "") -> None:
        self.redis_url = redis_url
        self._client: Any = None

    async def connect(self) -> None:
        if self._client is not None:
            return
        if self.redis_url:
            self._client = aioredis.from_url(self.redis_url, decode_responses=True)
            await self._client.ping()
        else:
            self._client = fake_aioredis.FakeRedis(decode_responses=True)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> Any:
        if self._client is None:
            raise RuntimeError("RedisManager is not connected")
        return self._client

    async def check_rate_limit(self, key_id: str, rpm_limit: int) -> tuple[bool, int, int]:
        """Fixed 60s window counter per API key. Returns (allowed, current_count, retry_after_sec)."""
        now = int(time.time())
        bucket = now // 60
        retry_after = 60 - (now % 60)
        rkey = f"rl:{key_id}:{bucket}"
        pipe = self.client.pipeline()
        pipe.incr(rkey)
        pipe.expire(rkey, 65)
        res = await pipe.execute()
        count = int(res[0])
        return count <= rpm_limit, count, retry_after

    async def get_cb_state(self, provider: str) -> dict[str, Any]:
        raw = await self.client.hgetall(f"cb:{provider}")
        if not raw:
            return {"state": "CLOSED", "failures": 0, "opened_at": 0.0}
        return {
            "state": raw.get("state", "CLOSED"),
            "failures": int(raw.get("failures", 0)),
            "opened_at": float(raw.get("opened_at", 0.0)),
        }

    async def is_provider_available(self, provider: str, cooldown_sec: int) -> tuple[bool, str]:
        cb = await self.get_cb_state(provider)
        state = cb["state"]
        if state == "CLOSED":
            return True, "CLOSED"
        if state == "OPEN":
            elapsed = time.time() - cb["opened_at"]
            if elapsed >= cooldown_sec:
                await self.client.hset(f"cb:{provider}", mapping={"state": "HALF_OPEN"})
                return True, "HALF_OPEN"
            return False, "OPEN"
        return True, "HALF_OPEN"

    async def record_provider_success(self, provider: str) -> None:
        await self.client.hset(
            f"cb:{provider}",
            mapping={"state": "CLOSED", "failures": "0", "opened_at": "0"},
        )

    async def record_provider_failure(
        self, provider: str, threshold: int, window_sec: int = 60
    ) -> str:
        key = f"cb:{provider}"
        fail_win_key = f"cb_fail:{provider}"
        pipe = self.client.pipeline()
        pipe.incr(fail_win_key)
        pipe.expire(fail_win_key, window_sec)
        res = await pipe.execute()
        failures = int(res[0])

        cur = await self.get_cb_state(provider)
        if cur["state"] == "HALF_OPEN" or failures >= threshold:
            await self.client.hset(
                key,
                mapping={"state": "OPEN", "failures": str(failures), "opened_at": str(time.time())},
            )
            return "OPEN"
        await self.client.hset(key, mapping={"state": "CLOSED", "failures": str(failures)})
        return "CLOSED"

    async def push_stream(self, stream: str, payload: dict[str, Any]) -> None:
        await self.client.xadd(stream, {"payload": json.dumps(payload)}, maxlen=10000, approximate=True)

    async def l1_cache_get(self, key: str) -> dict[str, Any] | None:
        raw = await self.client.get(key)
        return json.loads(raw) if raw else None

    async def l1_cache_set(self, key: str, value: dict[str, Any], ttl_seconds: int) -> None:
        await self.client.set(key, json.dumps(value), ex=max(1, ttl_seconds))

    async def incr_cache_metric(self, team_id: str, hit: bool) -> None:
        field = "hits" if hit else "misses"
        await self.client.hincrby(f"cache_stats:{team_id}", field, 1)
        await self.client.hincrby("cache_stats:global", field, 1)

    async def get_cache_stats(self, team_id: str | None = None) -> dict[str, Any]:
        key = f"cache_stats:{team_id}" if team_id else "cache_stats:global"
        raw = await self.client.hgetall(key)
        hits = int(raw.get("hits", 0))
        misses = int(raw.get("misses", 0))
        total = hits + misses
        return {
            "hits": hits,
            "misses": misses,
            "total": total,
            "hit_rate": round((hits / total) if total else 0.0, 4),
        }
