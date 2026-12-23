from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from typing import Any

from app.config import KNOWN_MODEL_PROVIDERS, ROUTING_POLICIES, Settings
from app.providers import ProviderClient, ProviderError
from app.redis_client import RedisManager


@dataclass
class RouteCandidate:
    provider: str
    model: str
    ab_variant: str | None = None


def parse_chaos_header(header_val: str | None) -> set[str]:
    """Parse X-Tomato-Chaos: fail-provider=<name> (supports comma-separated names)."""
    if not header_val:
        return set()
    failed: set[str] = set()
    for part in header_val.split(";"):
        part = part.strip()
        if part.lower().startswith("fail-provider="):
            names = part.split("=", 1)[1]
            for n in names.split(","):
                if n.strip():
                    failed.add(n.strip().lower())
    return failed


def build_candidate_chain(
    requested_model: str,
    team: dict[str, Any],
    settings: Settings,
    route_override: str | None = None,
) -> list[RouteCandidate]:
    policy = (route_override or team.get("routing_policy") or "fastest").lower()
    if settings.enable_mock_provider and requested_model == "mock-fast":
        return [RouteCandidate(provider="mock", model="mock-fast")]

    # Allow explicit "provider/model" syntax too
    if "/" in requested_model:
        prov, mod = requested_model.split("/", 1)
        if prov in ("groq", "gemini"):
            base = [RouteCandidate(provider=prov, model=mod)]
            for p, m in ROUTING_POLICIES.get(policy, ROUTING_POLICIES["fastest"]):
                if (p, m) != (prov, mod):
                    base.append(RouteCandidate(provider=p, model=m))
            return base

    if requested_model in KNOWN_MODEL_PROVIDERS:
        prov = KNOWN_MODEL_PROVIDERS[requested_model]
        base = [RouteCandidate(provider=prov, model=requested_model)]
        for p, m in ROUTING_POLICIES.get(policy, ROUTING_POLICIES["fastest"]):
            if (p, m) != (prov, requested_model):
                base.append(RouteCandidate(provider=p, model=m))
        return base

    # Unknown model (e.g. "auto") -> route by team's policy (or A/B test config)
    ab_cfg = team.get("ab_config")
    if policy == "ab_test" and isinstance(ab_cfg, dict) and ab_cfg.get("a") and ab_cfg.get("b"):
        a = ab_cfg["a"]
        b = ab_cfg["b"]
        weight_a = float(a.get("weight", 0.5))
        pick_a = random.random() < weight_a
        first = RouteCandidate(a["provider"], a["model"], ab_variant="A") if pick_a else RouteCandidate(b["provider"], b["model"], ab_variant="B")
        second = RouteCandidate(b["provider"], b["model"], ab_variant="B") if pick_a else RouteCandidate(a["provider"], a["model"], ab_variant="A")
        chain = [first, second]
        for p, m in ROUTING_POLICIES["fastest"]:
            if all((c.provider, c.model) != (p, m) for c in chain):
                chain.append(RouteCandidate(p, m, ab_variant=first.ab_variant))
        return chain

    pairs = ROUTING_POLICIES.get(policy, ROUTING_POLICIES["fastest"])
    return [RouteCandidate(provider=p, model=m) for p, m in pairs]


class GatewayRouter:
    """Executes routing policy with retries, exponential backoff, circuit breaker, and chaos failover."""

    def __init__(self, providers: ProviderClient, redis: RedisManager, settings: Settings) -> None:
        self.providers = providers
        self.redis = redis
        self.settings = settings

    async def execute_non_stream(
        self,
        candidates: list[RouteCandidate],
        body: dict[str, Any],
        chaos_providers: set[str],
    ) -> tuple[dict[str, Any], RouteCandidate, bool, bool]:
        """Returns (response_json, chosen_candidate, fallback_used, chaos_triggered)."""
        last_err: ProviderError | None = None
        chaos_triggered = False

        for idx, cand in enumerate(candidates):
            fallback_used = idx > 0
            if cand.provider in chaos_providers:
                chaos_triggered = True
                last_err = ProviderError(
                    503,
                    f"Chaos injection forced failure for provider '{cand.provider}'",
                    cand.provider,
                    retryable=True,
                )
                continue

            avail, cb_state = await self.redis.is_provider_available(
                cand.provider, self.settings.circuit_breaker_cooldown_seconds
            )
            if not avail:
                last_err = ProviderError(
                    503,
                    f"Circuit breaker OPEN for '{cand.provider}'",
                    cand.provider,
                    retryable=True,
                )
                continue

            max_attempts = 2
            for attempt in range(max_attempts):
                try:
                    data = await self.providers.chat_completion(cand.provider, cand.model, body)
                    await self.redis.record_provider_success(cand.provider)
                    return data, cand, fallback_used, chaos_triggered
                except ProviderError as exc:
                    last_err = exc
                    if not exc.retryable:
                        raise exc
                    await self.redis.record_provider_failure(
                        cand.provider, self.settings.circuit_breaker_threshold
                    )
                    if attempt + 1 < max_attempts:
                        await asyncio.sleep(0.08 * (2**attempt) + random.uniform(0, 0.04))

        raise last_err or ProviderError(503, "All LLM providers failed or circuit breakers are open", "none")

    async def open_stream_with_fallback(
        self,
        candidates: list[RouteCandidate],
        body: dict[str, Any],
        chaos_providers: set[str],
    ) -> tuple[Any, RouteCandidate, bool, bool]:
        """Try candidates until one opens an SSE stream without immediate 429/5xx/chaos error."""
        last_err: ProviderError | None = None
        chaos_triggered = False

        for idx, cand in enumerate(candidates):
            fallback_used = idx > 0
            if cand.provider in chaos_providers:
                chaos_triggered = True
                last_err = ProviderError(
                    503,
                    f"Chaos injection forced stream failure for provider '{cand.provider}'",
                    cand.provider,
                    retryable=True,
                )
                continue

            avail, _ = await self.redis.is_provider_available(
                cand.provider, self.settings.circuit_breaker_cooldown_seconds
            )
            if not avail:
                last_err = ProviderError(
                    503,
                    f"Circuit breaker OPEN for '{cand.provider}'",
                    cand.provider,
                    retryable=True,
                )
                continue

            try:
                gen = self.providers.chat_completion_stream(cand.provider, cand.model, body)
                first_chunk = await gen.__anext__()
                return (first_chunk, gen), cand, fallback_used, chaos_triggered
            except StopAsyncIteration:
                await self.redis.record_provider_failure(
                    cand.provider, self.settings.circuit_breaker_threshold
                )
                last_err = ProviderError(502, f"{cand.provider} returned empty stream", cand.provider)
            except ProviderError as exc:
                last_err = exc
                if not exc.retryable:
                    raise exc
                await self.redis.record_provider_failure(
                    cand.provider, self.settings.circuit_breaker_threshold
                )

        raise last_err or ProviderError(503, "All streaming providers unavailable", "none")
