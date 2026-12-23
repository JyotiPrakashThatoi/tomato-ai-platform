from __future__ import annotations

import asyncio
import json
import logging
import signal

from redis.exceptions import ResponseError

from app.config import get_settings
from app.db import PostgresStore
from app.evals import execute_eval_run
from app.providers import ProviderClient
from app.redis_client import RedisManager
from app.router import GatewayRouter
from app.traces import EVAL_STREAM, TRACE_STREAM, persist_trace_and_usage

logging.basicConfig(level=logging.INFO, format="%(asctime)s [worker] %(levelname)s %(message)s")
logger = logging.getLogger("tomato.worker")

GROUP_NAME = "tomato-workers"
CONSUMER_NAME = "worker-1"


async def ensure_groups(redis: RedisManager) -> None:
    for stream in (TRACE_STREAM, EVAL_STREAM):
        try:
            await redis.client.xgroup_create(stream, GROUP_NAME, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise


async def run_worker() -> None:
    settings = get_settings()
    if not settings.database_url or not settings.redis_url:
        raise RuntimeError("Worker requires DATABASE_URL and REDIS_URL")

    store = PostgresStore(settings.database_url)
    redis = RedisManager(settings.redis_url)
    providers = ProviderClient(settings)
    await store.init()
    await redis.connect()
    await ensure_groups(redis)

    router = GatewayRouter(providers, redis, settings)
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("Tomato async worker started (traces + evals)")
    try:
        while not stop_event.is_set():
            try:
                entries = await redis.client.xreadgroup(
                    GROUP_NAME,
                    CONSUMER_NAME,
                    streams={TRACE_STREAM: ">", EVAL_STREAM: ">"},
                    count=25,
                    block=1000,
                )
            except Exception as exc:
                logger.warning("xreadgroup error: %s", exc)
                await asyncio.sleep(1.0)
                continue

            if not entries:
                continue

            for stream_name, messages in entries:
                for msg_id, fields in messages:
                    try:
                        payload = json.loads(fields.get("payload", "{}"))
                        if stream_name == TRACE_STREAM:
                            await persist_trace_and_usage(store, payload)
                        elif stream_name == EVAL_STREAM:
                            run_id = payload.get("run_id")
                            if run_id:
                                await execute_eval_run(run_id, store, router, settings)
                        await redis.client.xack(stream_name, GROUP_NAME, msg_id)
                    except Exception as exc:
                        logger.exception("Failed processing %s msg %s: %s", stream_name, msg_id, exc)
    finally:
        await providers.close()
        await redis.close()
        await store.close()
        logger.info("Tomato async worker stopped")


if __name__ == "__main__":
    asyncio.run(run_worker())
