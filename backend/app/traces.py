from __future__ import annotations

import asyncio
import json
from typing import Any

from app.redis_client import RedisManager

TRACE_STREAM = "tomato:traces"
EVAL_STREAM = "tomato:evals"


async def emit_trace_nonblocking(redis: RedisManager, trace: dict[str, Any]) -> None:
    """Push trace event to Redis Streams so the hot path never blocks on Postgres writes."""
    try:
        await redis.push_stream(TRACE_STREAM, trace)
    except Exception:
        # Never break a user request if telemetry stream enqueue fails
        pass


async def persist_trace_and_usage(store: Any, trace: dict[str, Any]) -> None:
    await store.insert_trace(trace)
    if (
        trace.get("team_id")
        and not trace.get("cache_hit")
        and int(trace.get("status_code", 200)) < 400
        and int(trace.get("total_tokens", 0)) > 0
    ):
        await store.record_usage(
            team_id=trace["team_id"],
            tokens=int(trace["total_tokens"]),
            cost_inr=float(trace["cost_inr"]),
        )


def spawn_inline_trace_task(store: Any, redis: RedisManager, trace: dict[str, Any]) -> None:
    """Enqueue to Redis Stream; in single-process test/dev without worker, also persist asynchronously."""

    async def _run() -> None:
        await emit_trace_and_usage(store, redis, trace)

    asyncio.create_task(_run())


async def emit_trace_and_usage(store: Any, redis: RedisManager, trace: dict[str, Any]) -> None:
    await emit_trace_nonblocking(redis, trace)
    # In single-process / MemoryStore mode (no separate worker container), persist asynchronously off the hot path
    # In production Postgres mode, `worker.py` consumes `tomato:traces`, so skip duplicate DB write unless inline desired.
    from app.db import MemoryStore

    if isinstance(store, MemoryStore):
        await persist_trace_and_usage(store, trace)
