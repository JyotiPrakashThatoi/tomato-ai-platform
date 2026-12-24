from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from app.agent import run_refund_agent
from app.config import Settings, compute_cost_inr, get_settings
from app.db import BaseStore, MemoryStore, PostgresStore
from app.evals import execute_eval_run
from app.guardrails import check_blocked_topics, redact_messages, redact_pii, validate_json_schema
from app.prompts import get_prompt_cached, invalidate_prompt_cache
from app.providers import ProviderClient, ProviderError
from app.redis_client import RedisManager
from app.router import GatewayRouter, RouteCandidate, build_candidate_chain, parse_chaos_header
from app.semantic_cache import SemanticCacheService
from app.traces import EVAL_STREAM, spawn_inline_trace_task


def _openai_error(status_code: int, message: str, err_type: str = "api_error", code: str | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"message": message, "type": err_type, "code": code}},
    )


def _extract_last_user_text(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c
            if isinstance(c, list):
                return " ".join(p.get("text", "") for p in c if isinstance(p, dict))
    return ""


async def _run_shadow_traffic(
    store: Any,
    providers: ProviderClient,
    trace_id: str,
    team: dict[str, Any],
    primary_cand: RouteCandidate,
    primary_latency_ms: float,
    primary_cost: float,
    primary_preview: str,
    body: dict[str, Any],
) -> None:
    shadow_spec = team.get("shadow_model")
    sample_rate = float(team.get("shadow_sample_rate") or 0.0)
    if not shadow_spec or sample_rate <= 0.0 or random.random() > sample_rate:
        return

    if "/" in shadow_spec:
        s_prov, s_mod = shadow_spec.split("/", 1)
    else:
        s_prov, s_mod = "gemini", shadow_spec

    t0 = time.perf_counter()
    try:
        shadow_body = {**body, "stream": False}
        resp = await providers.chat_completion(s_prov, s_mod, shadow_body)
        s_lat = round((time.perf_counter() - t0) * 1000.0, 2)
        usage = resp.get("usage") or {}
        s_cost = compute_cost_inr(
            s_mod, int(usage.get("prompt_tokens", 0)), int(usage.get("completion_tokens", 0))
        )
        s_txt = (resp.get("choices", [{}])[0].get("message", {}).get("content") or "")[:300]
        await store.insert_shadow_comparison(
            {
                "trace_id": trace_id,
                "team_id": team["id"],
                "primary_provider": primary_cand.provider,
                "primary_model": primary_cand.model,
                "shadow_provider": s_prov,
                "shadow_model": s_mod,
                "primary_latency_ms": primary_latency_ms,
                "shadow_latency_ms": s_lat,
                "primary_cost_inr": primary_cost,
                "shadow_cost_inr": s_cost,
                "primary_preview": primary_preview[:300],
                "shadow_preview": s_txt,
            }
        )
    except Exception:
        pass


class EvalTeamRequest(BaseModel):
    name: str | None = None
    rpm: int | None = 60
    budget_inr: float | None = 500.0
    token_budget: int | None = 2_000_000
    blocked_topics: list[str] = Field(default_factory=list)
    routing_policy: str = "fastest"


class CreateTeamRequest(BaseModel):
    name: str
    routing_policy: str = "fastest"
    rpm_limit: int = 60
    budget_inr: float = 500.0
    token_budget: int = 2_000_000
    blocked_topics: list[str] = Field(default_factory=list)
    cache_enabled: bool = True
    cache_threshold: float = 0.92
    cache_ttl_seconds: int = 3600


class UpdateTeamRequest(BaseModel):
    routing_policy: str | None = None
    rpm_limit: int | None = None
    budget_inr: float | None = None
    token_budget: int | None = None
    blocked_topics: list[str] | None = None
    cache_enabled: bool | None = None
    cache_threshold: float | None = None
    cache_ttl_seconds: int | None = None
    shadow_model: str | None = None
    shadow_sample_rate: float | None = None
    ab_config: dict[str, Any] | None = None
    is_active: bool | None = None


class CreateKeyRequest(BaseModel):
    label: str = "service-key"
    rpm_override: int | None = None


class UpdateKeyRequest(BaseModel):
    is_active: bool


class CreatePromptRequest(BaseModel):
    slug: str
    description: str = ""
    template: str
    variables: list[str] = Field(default_factory=list)


class PromotePromptRequest(BaseModel):
    version: int


class CreateDatasetRequest(BaseModel):
    name: str
    description: str = ""
    cases: list[dict[str, Any]]


class CreateEvalRunRequest(BaseModel):
    dataset_id: str
    prompt_slug: str = "refund_agent_system"
    versions: list[int] = Field(default_factory=lambda: [1, 2])
    models: list[str] = Field(
        default_factory=lambda: ["groq/openai/gpt-oss-20b", "gemini/gemini-3.5-flash-lite"]
    )


class AgentChatRequest(BaseModel):
    message: str
    model: str = "auto"


class McpAskRequest(BaseModel):
    question: str


def create_app(
    settings_override: Settings | None = None,
    store_override: BaseStore | None = None,
    redis_override: RedisManager | None = None,
    provider_override: ProviderClient | None = None,
) -> FastAPI:
    settings = settings_override or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = store_override or (
            PostgresStore(settings.database_url) if settings.database_url else MemoryStore()
        )
        redis = redis_override or RedisManager(settings.redis_url)
        providers = provider_override or ProviderClient(settings)
        cache = SemanticCacheService(settings, redis)
        router = GatewayRouter(providers, redis, settings)

        await store.init()
        await redis.connect()

        app.state.settings = settings
        app.state.store = store
        app.state.redis = redis
        app.state.providers = providers
        app.state.cache = cache
        app.state.router = router
        try:
            yield
        finally:
            await cache.close()
            await providers.close()
            await redis.close()
            await store.close()

    app = FastAPI(title="Tomato AI Platform", version="1.0.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "tomato-ai-gateway"}

    # ==========================================================
    # Automated Grader Test Hooks (M1/M2/M3/M5 eval contract)
    # ==========================================================
    @app.get("/api/eval/providers")
    async def eval_providers() -> dict[str, list[str]]:
        if not settings.enable_eval_hooks:
            raise HTTPException(status_code=404, detail="Eval hooks disabled")
        providers: ProviderClient = app.state.providers
        return {"providers": providers.configured_providers()}

    @app.post("/api/eval/team")
    async def eval_create_team(req: EvalTeamRequest) -> dict[str, Any]:
        if not settings.enable_eval_hooks:
            raise HTTPException(status_code=404, detail="Eval hooks disabled")
        store = app.state.store
        team_name = req.name or f"eval-team-{uuid.uuid4().hex[:8]}"
        created = await store.create_team_with_key(
            name=team_name,
            routing_policy=req.routing_policy,
            rpm_limit=req.rpm if req.rpm is not None else 60,
            budget_inr=req.budget_inr if req.budget_inr is not None else 500.0,
            token_budget=req.token_budget if req.token_budget is not None else 2_000_000,
            blocked_topics=req.blocked_topics,
        )
        return {
            "api_key": created["api_key"],
            "team_id": created["team"]["id"],
            "team_name": team_name,
        }

    # ==========================================================
    # Core Data Plane: OpenAI-Compatible Chat Completions (M1-M5)
    # ==========================================================
    async def _run_gateway_completion(
        body: dict[str, Any],
        raw_key: str,
        chaos_header: str | None = None,
        route_override: str | None = None,
        cache_bypass: bool = False,
    ) -> Any:
        t_start = time.perf_counter()
        store = app.state.store
        redis: RedisManager = app.state.redis
        cache: SemanticCacheService = app.state.cache
        router: GatewayRouter = app.state.router
        providers: ProviderClient = app.state.providers

        trace_id = str(uuid.uuid4())
        team = await store.get_team_by_api_key(raw_key)
        if not team:
            return _openai_error(401, "Invalid Tomato API key", "authentication_error", "invalid_api_key")
        if not team.get("is_active", True):
            return _openai_error(403, f"Team '{team['name']}' is currently disabled", "permission_error", "team_disabled")

        # 1. Per-key RPM check (M3)
        rpm_limit = int(team.get("effective_rpm") or 60)
        allowed, cur_rpm, retry_after = await redis.check_rate_limit(team["api_key_id"], rpm_limit)
        if not allowed:
            lat = round((time.perf_counter() - t_start) * 1000.0, 2)
            spawn_inline_trace_task(
                store,
                redis,
                {
                    "id": trace_id,
                    "team_id": team["id"],
                    "team_name": team["name"],
                    "api_key_id": team["api_key_id"],
                    "route": route_override or team["routing_policy"],
                    "requested_model": body.get("model", "auto"),
                    "provider": "none",
                    "model": "none",
                    "latency_ms": lat,
                    "gateway_overhead_ms": lat,
                    "status_code": 429,
                    "error_message": f"RPM limit exceeded ({cur_rpm}/{rpm_limit})",
                },
            )
            resp = _openai_error(
                429,
                f"Rate limit exceeded: {cur_rpm}/{rpm_limit} requests per minute.",
                "rate_limit_error",
                "rate_limit_exceeded",
            )
            resp.headers["Retry-After"] = str(retry_after)
            return resp

        # 2. Per-team INR & token budget check (M3)
        if float(team["spent_inr"]) >= float(team["budget_inr"]) or int(team["tokens_used"]) >= int(team["token_budget"]):
            lat = round((time.perf_counter() - t_start) * 1000.0, 2)
            spawn_inline_trace_task(
                store,
                redis,
                {
                    "id": trace_id,
                    "team_id": team["id"],
                    "team_name": team["name"],
                    "api_key_id": team["api_key_id"],
                    "route": route_override or team["routing_policy"],
                    "requested_model": body.get("model", "auto"),
                    "provider": "none",
                    "model": "none",
                    "latency_ms": lat,
                    "gateway_overhead_ms": lat,
                    "status_code": 429,
                    "error_message": "Team budget exhausted",
                },
            )
            return _openai_error(
                429,
                f"Team budget exhausted (spent ₹{team['spent_inr']:.2f} / ₹{team['budget_inr']:.2f}, "
                f"tokens {team['tokens_used']}/{team['token_budget']}).",
                "insufficient_quota",
                "budget_exceeded",
            )

        messages = body.get("messages") or []
        requested_model = body.get("model") or "auto"
        route_policy = route_override or team["routing_policy"]
        stream = bool(body.get("stream", False))

        # 3. Blocked-topics guardrail (M5)
        blocked_topic = check_blocked_topics(messages, team.get("blocked_topics") or [])
        if blocked_topic:
            lat = round((time.perf_counter() - t_start) * 1000.0, 2)
            redacted_msgs, pii_cnt = redact_messages(messages)
            spawn_inline_trace_task(
                store,
                redis,
                {
                    "id": trace_id,
                    "team_id": team["id"],
                    "team_name": team["name"],
                    "api_key_id": team["api_key_id"],
                    "route": route_policy,
                    "requested_model": requested_model,
                    "provider": "guardrail",
                    "model": "policy-engine",
                    "latency_ms": lat,
                    "gateway_overhead_ms": lat,
                    "pii_redacted_count": pii_cnt,
                    "blocked": True,
                    "status_code": 400,
                    "error_message": f"Blocked topic detected: {blocked_topic}",
                    "request_preview": _extract_last_user_text(redacted_msgs)[:300],
                },
            )
            return _openai_error(
                400,
                f"Request blocked by team content policy (matched topic: '{blocked_topic}').",
                "invalid_request_error",
                "content_policy_violation",
            )

        # 4. PII redaction before provider AND before logs (M5 + Hindi bonus)
        clean_messages, pii_count = redact_messages(messages)
        clean_body = {**body, "messages": clean_messages}
        req_preview = _extract_last_user_text(clean_messages)[:300]

        # 5. Semantic cache lookup (M4)
        cache_hit_obj = await cache.lookup(store, clean_body, team, bypass=cache_bypass)
        if cache_hit_obj:
            cached_resp = dict(cache_hit_obj["response"])
            cached_resp["model"] = cache_hit_obj["model"]
            lat = round((time.perf_counter() - t_start) * 1000.0, 2)
            resp_text = (cached_resp.get("choices", [{}])[0].get("message", {}).get("content") or "")[:300]
            spawn_inline_trace_task(
                store,
                redis,
                {
                    "id": trace_id,
                    "team_id": team["id"],
                    "team_name": team["name"],
                    "api_key_id": team["api_key_id"],
                    "route": route_policy,
                    "requested_model": requested_model,
                    "provider": cache_hit_obj["provider"],
                    "model": cache_hit_obj["model"],
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "cost_inr": 0.0,
                    "latency_ms": lat,
                    "gateway_overhead_ms": lat,
                    "cache_hit": True,
                    "pii_redacted_count": pii_count,
                    "status_code": 200,
                    "request_preview": req_preview,
                    "response_preview": resp_text,
                },
            )
            headers = {
                "X-Tomato-Provider": cache_hit_obj["provider"],
                "X-Tomato-Model": cache_hit_obj["model"],
                "X-Tomato-Cache-Hit": "true",
                "X-Tomato-Trace-Id": trace_id,
            }
            if stream:
                async def _cached_sse():
                    cid = cached_resp.get("id", f"chatcmpl-{uuid.uuid4().hex[:10]}")
                    content = cached_resp.get("choices", [{}])[0].get("message", {}).get("content") or ""
                    chunk = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": cache_hit_obj["model"],
                        "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}],
                    }
                    yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
                    end = {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": cache_hit_obj["model"],
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    }
                    yield f"data: {json.dumps(end)}\n\n".encode("utf-8")
                    yield b"data: [DONE]\n\n"

                return StreamingResponse(_cached_sse(), media_type="text/event-stream", headers=headers)
            cached_resp["_tomato"] = {
                "trace_id": trace_id,
                "provider": cache_hit_obj["provider"],
                "model": cache_hit_obj["model"],
                "cost_inr": 0.0,
                "cache_hit": True,
                "fallback_used": False,
                "pii_redacted_count": pii_count,
                "schema_repaired": False,
            }
            return JSONResponse(content=cached_resp, headers=headers)

        # 6. Build routing chain & parse X-Tomato-Chaos (M2)
        candidates = build_candidate_chain(requested_model, team, settings, route_override=route_override)
        chaos_providers = parse_chaos_header(chaos_header)

        # 7A. Streaming path (M1/M2)
        if stream:
            overhead_before_upstream = (time.perf_counter() - t_start) * 1000.0
            try:
                (first_chunk, gen), chosen, fallback_used, chaos_triggered = await router.open_stream_with_fallback(
                    candidates, clean_body, chaos_providers
                )
            except ProviderError as exc:
                lat = round((time.perf_counter() - t_start) * 1000.0, 2)
                spawn_inline_trace_task(
                    store,
                    redis,
                    {
                        "id": trace_id,
                        "team_id": team["id"],
                        "team_name": team["name"],
                        "api_key_id": team["api_key_id"],
                        "route": route_policy,
                        "requested_model": requested_model,
                        "provider": exc.provider,
                        "model": "none",
                        "latency_ms": lat,
                        "gateway_overhead_ms": round(overhead_before_upstream, 2),
                        "chaos_triggered": bool(chaos_providers),
                        "pii_redacted_count": pii_count,
                        "status_code": exc.status_code,
                        "error_message": exc.message,
                        "request_preview": req_preview,
                    },
                )
                return _openai_error(exc.status_code, exc.message, "upstream_error")

            headers = {
                "X-Tomato-Provider": chosen.provider,
                "X-Tomato-Model": chosen.model,
                "X-Tomato-Cache-Hit": "false",
                "X-Tomato-Fallback-Used": str(fallback_used).lower(),
                "X-Tomato-Gateway-Overhead-Ms": str(round(overhead_before_upstream, 2)),
                "X-Tomato-Trace-Id": trace_id,
                "Cache-Control": "no-cache",
            }

            async def _stream_wrapper():
                prompt_toks = 0
                comp_toks = 0
                collected_text: list[str] = []
                upstream_time_ms = 0.0

                def _inspect_sse_bytes(raw: bytes) -> None:
                    nonlocal prompt_toks, comp_toks
                    text = raw.decode("utf-8", errors="ignore")
                    for line in text.splitlines():
                        if not line.startswith("data:"):
                            continue
                        payload_str = line[5:].strip()
                        if not payload_str or payload_str == "[DONE]":
                            continue
                        try:
                            obj = json.loads(payload_str)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(obj.get("usage"), dict):
                            u = obj["usage"]
                            prompt_toks = int(u.get("prompt_tokens") or prompt_toks)
                            comp_toks = int(u.get("completion_tokens") or comp_toks)
                        for ch in obj.get("choices") or []:
                            delta = ch.get("delta") or {}
                            if isinstance(delta.get("content"), str):
                                collected_text.append(delta["content"])

                _inspect_sse_bytes(first_chunk)
                yield first_chunk
                try:
                    t_up = time.perf_counter()
                    async for chunk in gen:
                        upstream_time_ms += (time.perf_counter() - t_up) * 1000.0
                        _inspect_sse_bytes(chunk)
                        yield chunk
                        t_up = time.perf_counter()
                    await redis.record_provider_success(chosen.provider)
                except ProviderError:
                    await redis.record_provider_failure(
                        chosen.provider, settings.circuit_breaker_threshold
                    )
                finally:
                    total_lat = round((time.perf_counter() - t_start) * 1000.0, 2)
                    full_out = "".join(collected_text)
                    safe_out, _ = redact_pii(full_out)
                    if prompt_toks == 0:
                        prompt_toks = max(1, len(req_preview) // 4)
                    if comp_toks == 0 and full_out:
                        comp_toks = max(1, len(full_out) // 4)
                    tot_toks = prompt_toks + comp_toks
                    cost = compute_cost_inr(chosen.model, prompt_toks, comp_toks)
                    spawn_inline_trace_task(
                        store,
                        redis,
                        {
                            "id": trace_id,
                            "team_id": team["id"],
                            "team_name": team["name"],
                            "api_key_id": team["api_key_id"],
                            "route": route_policy,
                            "requested_model": requested_model,
                            "provider": chosen.provider,
                            "model": chosen.model,
                            "ab_variant": chosen.ab_variant,
                            "prompt_tokens": prompt_toks,
                            "completion_tokens": comp_toks,
                            "total_tokens": tot_toks,
                            "cost_inr": cost,
                            "latency_ms": total_lat,
                            "gateway_overhead_ms": round(overhead_before_upstream, 2),
                            "cache_hit": False,
                            "fallback_used": fallback_used,
                            "chaos_triggered": chaos_triggered,
                            "pii_redacted_count": pii_count,
                            "status_code": 200,
                            "request_preview": req_preview,
                            "response_preview": safe_out[:300],
                        },
                    )

            return StreamingResponse(_stream_wrapper(), media_type="text/event-stream", headers=headers)

        # 7B. Non-streaming path (M1/M2/M5 JSON schema validation + 1 repair retry)
        t_up_start = time.perf_counter()
        try:
            resp_json, chosen, fallback_used, chaos_triggered = await router.execute_non_stream(
                candidates, clean_body, chaos_providers
            )
        except ProviderError as exc:
            lat = round((time.perf_counter() - t_start) * 1000.0, 2)
            spawn_inline_trace_task(
                store,
                redis,
                {
                    "id": trace_id,
                    "team_id": team["id"],
                    "team_name": team["name"],
                    "api_key_id": team["api_key_id"],
                    "route": route_policy,
                    "requested_model": requested_model,
                    "provider": exc.provider,
                    "model": "none",
                    "latency_ms": lat,
                    "chaos_triggered": bool(chaos_providers),
                    "pii_redacted_count": pii_count,
                    "status_code": exc.status_code,
                    "error_message": exc.message,
                    "request_preview": req_preview,
                },
            )
            return _openai_error(exc.status_code, exc.message, "upstream_error")

        upstream_ms = (time.perf_counter() - t_up_start) * 1000.0
        schema_repaired = False
        rf = clean_body.get("response_format")
        msg_obj = resp_json.get("choices", [{}])[0].get("message", {})
        raw_content = msg_obj.get("content") or ""

        if rf and not msg_obj.get("tool_calls"):
            ok, normalized_json, val_err = validate_json_schema(raw_content, rf)
            if ok:
                msg_obj["content"] = normalized_json
            else:
                # One automatic repair retry (M5)
                repair_messages = [
                    *clean_messages,
                    {"role": "assistant", "content": raw_content},
                    {
                        "role": "user",
                        "content": f"Your previous output failed JSON validation: {val_err}. Return ONLY valid JSON matching the requested schema.",
                    },
                ]
                repair_body = {**clean_body, "messages": repair_messages, "temperature": 0.0}
                try:
                    rep_resp, rep_cand, _, _ = await router.execute_non_stream(
                        candidates, repair_body, chaos_providers
                    )
                    rep_text = rep_resp.get("choices", [{}])[0].get("message", {}).get("content") or ""
                    ok2, norm2, val_err2 = validate_json_schema(rep_text, rf)
                    if ok2:
                        schema_repaired = True
                        resp_json = rep_resp
                        resp_json["choices"][0]["message"]["content"] = norm2
                        chosen = rep_cand
                    else:
                        return _openai_error(502, f"Output failed JSON schema validation after repair retry: {val_err2}", "schema_validation_error")
                except ProviderError as exc:
                    return _openai_error(exc.status_code, f"Repair retry failed: {exc.message}", "upstream_error")

        usage = resp_json.get("usage") or {}
        prompt_toks = int(usage.get("prompt_tokens") or 0)
        comp_toks = int(usage.get("completion_tokens") or 0)
        tot_toks = int(usage.get("total_tokens") or (prompt_toks + comp_toks))
        cost = compute_cost_inr(chosen.model, prompt_toks, comp_toks)
        total_lat = round((time.perf_counter() - t_start) * 1000.0, 2)
        overhead_ms = round(max(0.0, total_lat - upstream_ms), 2)

        final_out_text = resp_json.get("choices", [{}])[0].get("message", {}).get("content") or ""
        safe_out, _ = redact_pii(final_out_text)

        # Store in semantic cache asynchronously / fast
        await cache.store_response(
            store, clean_body, team, resp_json, chosen.provider, chosen.model, bypass=cache_bypass
        )

        # Emit async trace (never blocks hot path)
        spawn_inline_trace_task(
            store,
            redis,
            {
                "id": trace_id,
                "team_id": team["id"],
                "team_name": team["name"],
                "api_key_id": team["api_key_id"],
                "route": route_policy,
                "requested_model": requested_model,
                "provider": chosen.provider,
                "model": chosen.model,
                "ab_variant": chosen.ab_variant,
                "prompt_tokens": prompt_toks,
                "completion_tokens": comp_toks,
                "total_tokens": tot_toks,
                "cost_inr": cost,
                "latency_ms": total_lat,
                "gateway_overhead_ms": overhead_ms,
                "cache_hit": False,
                "fallback_used": fallback_used,
                "chaos_triggered": chaos_triggered,
                "pii_redacted_count": pii_count,
                "schema_repaired": schema_repaired,
                "status_code": 200,
                "request_preview": req_preview,
                "response_preview": safe_out[:300],
            },
        )

        # G3 Shadow traffic (non-blocking)
        if team.get("shadow_model") and float(team.get("shadow_sample_rate") or 0.0) > 0:
            asyncio.create_task(
                _run_shadow_traffic(
                    store,
                    providers,
                    trace_id,
                    team,
                    chosen,
                    total_lat,
                    cost,
                    safe_out,
                    clean_body,
                )
            )

        resp_json["_tomato"] = {
            "trace_id": trace_id,
            "provider": chosen.provider,
            "model": chosen.model,
            "cost_inr": cost,
            "cache_hit": False,
            "fallback_used": fallback_used,
            "pii_redacted_count": pii_count,
            "schema_repaired": schema_repaired,
        }
        headers = {
            "X-Tomato-Provider": chosen.provider,
            "X-Tomato-Model": chosen.model,
            "X-Tomato-Cache-Hit": "false",
            "X-Tomato-Fallback-Used": str(fallback_used).lower(),
            "X-Tomato-Latency-Ms": str(total_lat),
            "X-Tomato-Trace-Id": trace_id,
        }
        return JSONResponse(content=resp_json, headers=headers)

    @app.post("/v1/chat/completions")
    async def chat_completions(
        request: Request,
        authorization: str | None = Header(default=None),
        x_tomato_chaos: str | None = Header(default=None),
        x_tomato_route: str | None = Header(default=None),
        x_tomato_cache: str | None = Header(default=None),
    ):
        if not authorization or not authorization.lower().startswith("bearer "):
            return _openai_error(401, "Missing Bearer API key", "authentication_error", "missing_api_key")
        raw_key = authorization.split(" ", 1)[1].strip()
        try:
            body = await request.json()
        except Exception:
            return _openai_error(400, "Invalid JSON request body", "invalid_request_error")
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return _openai_error(400, "'messages' must be a list", "invalid_request_error")

        cache_bypass = (x_tomato_cache or "").strip().lower() == "bypass"
        return await _run_gateway_completion(
            body=body,
            raw_key=raw_key,
            chaos_header=x_tomato_chaos,
            route_override=x_tomato_route,
            cache_bypass=cache_bypass,
        )

    # ==========================================================
    # Control Plane & Admin APIs (G1, M6, M7, M8)
    # ==========================================================
    @app.get("/api/admin/teams")
    async def admin_list_teams() -> dict[str, Any]:
        return {"teams": await app.state.store.list_teams()}

    @app.post("/api/admin/teams")
    async def admin_create_team(req: CreateTeamRequest) -> dict[str, Any]:
        return await app.state.store.create_team_with_key(**req.model_dump())

    @app.patch("/api/admin/teams/{team_id}")
    async def admin_update_team(team_id: str, req: UpdateTeamRequest) -> dict[str, Any]:
        patch = {k: v for k, v in req.model_dump().items() if v is not None}
        updated = await app.state.store.update_team(team_id, patch)
        if not updated:
            raise HTTPException(status_code=404, detail="Team not found")
        return {"team": updated}

    @app.post("/api/admin/teams/{team_id}/keys")
    async def admin_create_key(team_id: str, req: CreateKeyRequest) -> dict[str, Any]:
        return await app.state.store.create_api_key(team_id, req.label, req.rpm_override)

    @app.delete("/api/admin/teams/{team_id}")
    async def admin_delete_team(team_id: str) -> dict[str, Any]:
        deleted = await app.state.store.delete_team(team_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Team not found")
        return {"deleted": True, "team_id": team_id}

    @app.patch("/api/admin/keys/{key_id}")
    async def admin_update_key(key_id: str, req: UpdateKeyRequest) -> dict[str, Any]:
        updated = await app.state.store.set_api_key_active(key_id, req.is_active)
        if not updated:
            raise HTTPException(status_code=404, detail="API key not found")
        return {"key": updated}

    @app.delete("/api/admin/keys/{key_id}")
    async def admin_delete_key(key_id: str) -> dict[str, Any]:
        deleted = await app.state.store.delete_api_key(key_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="API key not found")
        return {"deleted": True, "key_id": key_id}

    @app.get("/api/admin/circuit-breakers")
    async def admin_cb_status() -> dict[str, Any]:
        redis: RedisManager = app.state.redis
        providers: ProviderClient = app.state.providers
        out = {}
        for p in providers.configured_providers():
            out[p] = await redis.get_cb_state(p)
        return {"circuit_breakers": out}

    @app.post("/api/admin/circuit-breakers/{provider}/reset")
    async def admin_cb_reset(provider: str) -> dict[str, Any]:
        await app.state.redis.record_provider_success(provider)
        return {"provider": provider, "state": "CLOSED"}

    @app.get("/api/admin/prompts")
    async def admin_list_prompts() -> dict[str, Any]:
        return {"prompts": await app.state.store.list_prompts()}

    @app.post("/api/admin/prompts")
    async def admin_create_prompt(req: CreatePromptRequest) -> dict[str, Any]:
        rec = await app.state.store.create_prompt_version(
            slug=req.slug,
            template=req.template,
            description=req.description,
            variables=req.variables,
        )
        return {"prompt_version": rec}

    @app.post("/api/admin/prompts/{slug}/promote")
    async def admin_promote_prompt(slug: str, req: PromotePromptRequest) -> dict[str, Any]:
        res = await app.state.store.promote_prompt(slug, req.version)
        if not res:
            raise HTTPException(status_code=404, detail="Prompt or version not found")
        await invalidate_prompt_cache(app.state.redis, slug)
        return {"prompt": res}

    @app.get("/api/admin/evals/datasets")
    async def admin_list_datasets() -> dict[str, Any]:
        return {"datasets": await app.state.store.list_eval_datasets()}

    @app.post("/api/admin/evals/datasets")
    async def admin_create_dataset(req: CreateDatasetRequest) -> dict[str, Any]:
        return {"dataset": await app.state.store.create_eval_dataset(req.name, req.description, req.cases)}

    @app.get("/api/admin/evals/runs")
    async def admin_list_eval_runs() -> dict[str, Any]:
        return {"runs": await app.state.store.list_eval_runs()}

    @app.post("/api/admin/evals/runs")
    async def admin_trigger_eval_run(req: CreateEvalRunRequest) -> dict[str, Any]:
        store = app.state.store
        redis: RedisManager = app.state.redis
        run = await store.create_eval_run(req.dataset_id, req.prompt_slug, req.versions, req.models)
        if isinstance(store, MemoryStore):
            asyncio.create_task(execute_eval_run(run["id"], store, app.state.router, settings))
        else:
            await redis.push_stream(EVAL_STREAM, {"run_id": run["id"]})
        return {"run": run}

    @app.get("/api/admin/observability/metrics")
    async def admin_obs_metrics() -> dict[str, Any]:
        metrics = await app.state.store.get_observability_metrics()
        cache_stats = await app.state.redis.get_cache_stats()
        return {**metrics, "redis_cache_stats": cache_stats}

    @app.get("/api/admin/observability/traces")
    async def admin_obs_traces(limit: int = 50, team_id: str | None = None) -> dict[str, Any]:
        return {"traces": await app.state.store.list_traces(limit=limit, team_id=team_id)}

    @app.get("/api/admin/observability/shadow")
    async def admin_obs_shadow(limit: int = 25) -> dict[str, Any]:
        return {"comparisons": await app.state.store.list_shadow_comparisons(limit=limit)}

    # ==========================================================
    # Reference App: Tomato Refund-Resolution Agent (M8)
    # ==========================================================
    @app.get("/api/agent/orders")
    async def agent_list_orders() -> dict[str, Any]:
        orders = await app.state.store.list_orders()
        safe = [{**o, "customer_phone": "[MASKED]"} for o in orders]
        return {"orders": safe}

    @app.get("/api/agent/tickets")
    async def agent_list_tickets() -> dict[str, Any]:
        return {"tickets": await app.state.store.list_refund_tickets()}

    @app.post("/api/agent/chat")
    async def agent_chat(req: AgentChatRequest) -> dict[str, Any]:
        async def _call_gateway(gw_body: dict[str, Any], api_key: str) -> dict[str, Any]:
            resp = await _run_gateway_completion(body=gw_body, raw_key=api_key, cache_bypass=True)
            if isinstance(resp, JSONResponse):
                data = json.loads(resp.body.decode("utf-8"))
                if resp.status_code >= 400:
                    raise HTTPException(status_code=resp.status_code, detail=data)
                if resp.headers.get("X-Tomato-Trace-Id"):
                    data["_trace_id"] = resp.headers["X-Tomato-Trace-Id"]
                return data
            raise HTTPException(status_code=500, detail="Unexpected gateway response")

        return await run_refund_agent(
            user_message=req.message,
            store=app.state.store,
            redis=app.state.redis,
            gateway_call_fn=_call_gateway,
            model=req.model,
        )

    # ==========================================================
    # Bonus: MCP Server JSON-RPC 2.0 over HTTP (/mcp)
    # ==========================================================
    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Any:
        rpc = await request.json()
        req_id = rpc.get("id")
        method = rpc.get("method")
        params = rpc.get("params") or {}

        # MCP Streamable HTTP notifications (e.g. notifications/initialized) carry no id
        if req_id is None or (isinstance(method, str) and method.startswith("notifications/")):
            return Response(status_code=202)
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        tools_schema = [
            {
                "name": "which_team_spent_most",
                "description": "Find which Tomato product team spent the most INR across gateway requests.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "get_platform_metrics",
                "description": "Get gateway p50/p95 latency, error rate, cache hit rate, and spend by team.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "list_recent_errors",
                "description": "List recent failed or policy-blocked gateway traces.",
                "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 10}}},
            },
            {
                "name": "circuit_breaker_status",
                "description": "Inspect live circuit breaker states for all LLM providers.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "promote_prompt",
                "description": "Promote a prompt version live without redeploying.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"slug": {"type": "string"}, "version": {"type": "integer"}},
                    "required": ["slug", "version"],
                },
            },
        ]

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "tomato-ai-mcp", "version": "1.0.0"},
                },
            }
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools_schema}}

        async def _execute_mcp_tool(tname: str, targs: dict[str, Any]) -> dict[str, Any] | None:
            store = app.state.store
            redis: RedisManager = app.state.redis
            if tname == "which_team_spent_most":
                m = await store.get_observability_metrics()
                teams = m.get("spend_by_team") or []
                top = max(teams, key=lambda x: x["spend_inr"]) if teams else None
                return {"top_team": top, "all_teams": teams}
            if tname == "get_platform_metrics":
                return await store.get_observability_metrics()
            if tname == "list_recent_errors":
                traces = await store.list_traces(limit=100)
                errs = [t for t in traces if int(t.get("status_code", 200)) >= 400][: int(targs.get("limit", 10))]
                return {"errors": errs}
            if tname == "circuit_breaker_status":
                out = {}
                for p in app.state.providers.configured_providers():
                    out[p] = await redis.get_cb_state(p)
                return {"circuit_breakers": out}
            if tname == "promote_prompt":
                p = await store.promote_prompt(targs["slug"], int(targs["version"]))
                await invalidate_prompt_cache(redis, targs["slug"])
                return {"promoted": p}
            return None

        if method == "tools/call":
            tname = params.get("name")
            targs = params.get("arguments") or {}
            res_obj = await _execute_mcp_tool(str(tname), targs)
            if res_obj is None:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {tname}"}}

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(res_obj, indent=2)}]},
            }

        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    @app.post("/api/admin/mcp-ask")
    async def mcp_natural_language_ask(req: McpAskRequest) -> dict[str, Any]:
        """LLM-powered MCP client that discovers /mcp tools, executes them, and answers any platform question."""
        mcp_tools_resp = await mcp_endpoint(
            type("Req", (), {"json": staticmethod(lambda: asyncio.sleep(0, result={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))})()
        )
        mcp_tools = mcp_tools_resp["result"]["tools"]
        openai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["inputSchema"],
                },
            }
            for t in mcp_tools
        ]

        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": "You are Tomato AI Platform's MCP Assistant. Always call the relevant MCP tool(s) to answer the user's question accurately using real data (currency is INR ₹). Be concise.",
            },
            {"role": "user", "content": req.question},
        ]

        tool_logs: list[dict[str, Any]] = []
        answer = ""
        for _ in range(3):
            gw_resp = await _run_gateway_completion(
                body={
                    "model": "auto",
                    "messages": messages,
                    "tools": openai_tools,
                    "tool_choice": "auto",
                    "temperature": 0.1,
                },
                raw_key="tmt_admin_demo_key_001",
                cache_bypass=True,
            )
            if isinstance(gw_resp, JSONResponse):
                data = json.loads(gw_resp.body.decode("utf-8"))
                if gw_resp.status_code >= 400:
                    raise HTTPException(status_code=gw_resp.status_code, detail=data)
            else:
                raise HTTPException(status_code=500, detail="Unexpected gateway response")

            msg = data.get("choices", [{}])[0].get("message", {})
            tcalls = msg.get("tool_calls") or []
            if not tcalls:
                answer = msg.get("content") or ""
                break

            messages.append({"role": "assistant", "content": msg.get("content"), "tool_calls": tcalls})
            for tc in tcalls:
                fn = tc.get("function", {})
                fname = fn.get("name", "")
                raw_args = fn.get("arguments", "{}")
                try:
                    pargs = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                except json.JSONDecodeError:
                    pargs = {}
                mcp_res = await mcp_endpoint(
                    type(
                        "Req",
                        (),
                        {
                            "json": staticmethod(
                                lambda n=fname, a=pargs: asyncio.sleep(
                                    0,
                                    result={
                                        "jsonrpc": "2.0",
                                        "id": 2,
                                        "method": "tools/call",
                                        "params": {"name": n, "arguments": a},
                                    },
                                )
                            )
                        },
                    )()
                )
                txt = mcp_res.get("result", {}).get("content", [{}])[0].get("text", "{}")
                tool_logs.append({"tool": fname, "arguments": pargs, "mcp_response": mcp_res})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", f"call_{fname}"),
                        "name": fname,
                        "content": txt,
                    }
                )

        return {"answer": answer, "tools_called": tool_logs}

    return app


app = create_app()
