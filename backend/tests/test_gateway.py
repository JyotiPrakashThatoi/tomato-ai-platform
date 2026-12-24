from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings
from app.db import MemoryStore
from app.guardrails import redact_pii
from app.main import create_app
from app.providers import ProviderClient, ProviderError
from app.redis_client import RedisManager


class FakeProviderClient(ProviderClient):
    """Deterministic async provider simulator for testing routing, chaos, CB, tools, SSE, and schema repair."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.calls: list[dict[str, Any]] = []
        self.fail_providers: set[str] = set()
        self.force_bad_json_once: bool = False
        self.agent_step: int = 0

    def configured_providers(self) -> list[str]:
        return ["groq", "gemini"]

    async def chat_completion(self, provider: str, model: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append({"provider": provider, "model": model, "body": body})
        if provider in self.fail_providers:
            raise ProviderError(503, f"Simulated {provider} outage", provider, retryable=True)

        # Simulate tool-calling refund agent loop
        if body.get("tools"):
            msgs = body["messages"]
            has_tool_reply = any(m.get("role") == "tool" for m in msgs)
            tool_count = sum(1 for m in msgs if m.get("role") == "tool")
            if not has_tool_reply:
                return {
                    "id": "chatcmpl-tool-1",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "lookup_order",
                                            "arguments": json.dumps({"order_id": "ORD-101"}),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 15, "total_tokens": 55},
                }
            if tool_count == 1:
                return {
                    "id": "chatcmpl-tool-2",
                    "object": "chat.completion",
                    "created": 1700000001,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_2",
                                        "type": "function",
                                        "function": {
                                            "name": "issue_refund",
                                            "arguments": json.dumps(
                                                {"order_id": "ORD-101", "amount_inr": 540, "reason": "Spilled food"}
                                            ),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 60, "completion_tokens": 20, "total_tokens": 80},
                }
            return {
                "id": "chatcmpl-tool-3",
                "object": "chat.completion",
                "created": 1700000002,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "Refund of ₹540 has been issued for order ORD-101.",
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 80, "completion_tokens": 16, "total_tokens": 96},
            }

        # Simulate JSON schema repair scenario
        if body.get("response_format") and self.force_bad_json_once:
            self.force_bad_json_once = False
            return {
                "id": "chatcmpl-badjson",
                "object": "chat.completion",
                "created": 1700000000,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "{not valid json"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
            }

        if body.get("response_format"):
            return {
                "id": "chatcmpl-json",
                "object": "chat.completion",
                "created": 1700000000,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps({"decision": "refund", "order_id": "ORD-101"}),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 25, "completion_tokens": 12, "total_tokens": 37},
            }

        last_user = ""
        for m in reversed(body["messages"]):
            if m.get("role") == "user":
                last_user = str(m.get("content", ""))
                break

        return {
            "id": "chatcmpl-ok",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": f"[{provider}/{model}] ORD-101 refund escalation handled for: {last_user[:80]}",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50},
        }

    async def chat_completion_stream(self, provider: str, model: str, body: dict[str, Any]):
        self.calls.append({"provider": provider, "model": model, "body": body, "stream": True})
        if provider in self.fail_providers:
            raise ProviderError(503, f"Simulated {provider} stream outage", provider, retryable=True)

        for tok in ["Hello ", "from ", f"{provider}!"]:
            chunk = {
                "id": "chatcmpl-sse",
                "object": "chat.completion.chunk",
                "created": 1700000000,
                "model": model,
                "choices": [{"index": 0, "delta": {"content": tok}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
        end = {
            "id": "chatcmpl-sse",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 15, "completion_tokens": 3, "total_tokens": 18},
        }
        yield f"data: {json.dumps(end)}\n\n".encode("utf-8")
        yield b"data: [DONE]\n\n"


@pytest_asyncio.fixture
async def ctx():
    settings = Settings(
        enable_eval_hooks=True,
        embedding_mode="local",
        circuit_breaker_threshold=2,
        circuit_breaker_cooldown_seconds=1,
    )
    store = MemoryStore()
    redis = RedisManager("")
    fake_prov = FakeProviderClient(settings)
    app = create_app(
        settings_override=settings,
        store_override=store,
        redis_override=redis,
        provider_override=fake_prov,
    )
    await store.init()
    await redis.connect()
    app.state.settings = settings
    app.state.store = store
    app.state.redis = redis
    app.state.providers = fake_prov
    from app.router import GatewayRouter
    from app.semantic_cache import SemanticCacheService

    app.state.cache = SemanticCacheService(settings, redis)
    app.state.router = GatewayRouter(fake_prov, redis, settings)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, store, redis, fake_prov

    await app.state.cache.close()
    await redis.close()
    await store.close()


@pytest.mark.asyncio
async def test_eval_hooks_and_auto_routing(ctx):
    client, _, _, fake_prov = ctx

    pr = await client.get("/api/eval/providers")
    assert pr.status_code == 200
    assert pr.json()["providers"] == ["groq", "gemini"]

    tr = await client.post("/api/eval/team", json={"rpm": 10, "budget_inr": 50.0, "blocked_topics": ["crypto"]})
    assert tr.status_code == 200
    api_key = tr.json()["api_key"]
    assert api_key.startswith("tmt_")

    # Unknown model "auto" routes by team's fastest policy -> groq
    r = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Hi Tomato!"}]},
    )
    assert r.status_code == 200
    assert r.headers["X-Tomato-Provider"] == "groq"
    assert r.json()["choices"][0]["message"]["content"].startswith("[groq/")


@pytest.mark.asyncio
async def test_streaming_sse_and_chaos_fallback(ctx):
    client, _, _, _ = ctx
    tr = await client.post("/api/eval/team", json={})
    api_key = tr.json()["api_key"]

    # Chaos header forces groq to fail -> automatic fallback to gemini on stream!
    r = await client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {api_key}",
            "X-Tomato-Chaos": "fail-provider=groq",
        },
        json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "Stream test"}]},
    )
    assert r.status_code == 200
    assert r.headers["X-Tomato-Provider"] == "gemini"
    assert r.headers["X-Tomato-Fallback-Used"] == "true"
    assert "data: [DONE]" in r.text
    assert "gemini!" in r.text


@pytest.mark.asyncio
async def test_circuit_breaker_opens_and_recovers(ctx):
    client, _, redis, fake_prov = ctx
    tr = await client.post("/api/eval/team", json={})
    api_key = tr.json()["api_key"]

    fake_prov.fail_providers.add("groq")
    # First request triggers retries (2 failures >= threshold 2) -> opens groq CB and fails over to gemini
    r1 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Test CB 1"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["X-Tomato-Provider"] == "gemini"

    cb = await redis.get_cb_state("groq")
    assert cb["state"] == "OPEN"

    # Wait for cooldown (1s) -> HALF_OPEN probe succeeds when groq recovers
    fake_prov.fail_providers.discard("groq")
    await asyncio.sleep(1.1)
    r2 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "X-Tomato-Cache": "bypass"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Test CB 2"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["X-Tomato-Provider"] == "groq"
    cb_after = await redis.get_cb_state("groq")
    assert cb_after["state"] == "CLOSED"


@pytest.mark.asyncio
async def test_rate_limit_and_budget_enforcement(ctx):
    client, store, _, _ = ctx

    # RPM=2 check
    tr = await client.post("/api/eval/team", json={"rpm": 2, "budget_inr": 100.0})
    k1 = tr.json()["api_key"]
    for _ in range(2):
        ok = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {k1}", "X-Tomato-Cache": "bypass"},
            json={"model": "auto", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert ok.status_code == 200
    blocked = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {k1}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "ping 3"}]},
    )
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers

    # Budget exhaustion check
    tr2 = await client.post("/api/eval/team", json={"rpm": 60, "budget_inr": 0.0001})
    k2 = tr2.json()["api_key"]
    tid2 = tr2.json()["team_id"]
    first = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {k2}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "burn tiny budget"}]},
    )
    assert first.status_code == 200
    await asyncio.sleep(0.05)  # allow async trace usage update
    assert store.teams[tid2]["spent_inr"] > 0.0001

    second = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {k2}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "over budget"}]},
    )
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "budget_exceeded"


@pytest.mark.asyncio
async def test_guardrails_pii_english_hindi_blocked_topics_and_schema_repair(ctx):
    client, _, _, fake_prov = ctx

    # Unit check on English + Hindi PII redaction
    hindi_text = "मेरा आधार २३४५ ६७८९ ०१२३, पैन ABCDE1234F, ईमेल test@tomato.in और फ़ोन +91 9876543210 है।"
    redacted, cnt = redact_pii(hindi_text)
    assert "9876543210" not in redacted
    assert "ABCDE1234F" not in redacted
    assert "test@tomato.in" not in redacted
    assert "2345" not in redacted and "२३४५" not in redacted
    assert cnt >= 4

    tr = await client.post("/api/eval/team", json={"blocked_topics": ["cryptocurrency", "politics"]})
    api_key = tr.json()["api_key"]

    # Blocked topic
    blk = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Tell me about cryptocurrency mining"}]},
    )
    assert blk.status_code == 400
    assert blk.json()["error"]["code"] == "content_policy_violation"

    # PII stripped before provider receives message
    fake_prov.calls.clear()
    pii_req = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "auto",
            "messages": [{"role": "user", "content": "Call 9876543210 or email raj@example.com about PAN ABCDE1234F"}],
        },
    )
    assert pii_req.status_code == 200
    sent_to_provider = fake_prov.calls[-1]["body"]["messages"][0]["content"]
    assert "9876543210" not in sent_to_provider
    assert "raj@example.com" not in sent_to_provider
    assert "ABCDE1234F" not in sent_to_provider
    assert "[REDACTED_PHONE]" in sent_to_provider

    # JSON schema invalid -> automatic 1 repair retry
    fake_prov.force_bad_json_once = True
    schema_req = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "auto",
            "messages": [{"role": "user", "content": "Return decision JSON"}],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "refund_decision",
                    "schema": {
                        "type": "object",
                        "properties": {"decision": {"type": "string"}, "order_id": {"type": "string"}},
                        "required": ["decision", "order_id"],
                    },
                },
            },
        },
    )
    assert schema_req.status_code == 200
    assert schema_req.json()["_tomato"]["schema_repaired"] is True
    parsed = json.loads(schema_req.json()["choices"][0]["message"]["content"])
    assert parsed["decision"] == "refund"


@pytest.mark.asyncio
async def test_semantic_cache_isolation_and_entity_guard(ctx):
    client, _, _, fake_prov = ctx
    t1 = (await client.post("/api/eval/team", json={"name": "team-cache-a"})).json()["api_key"]
    t2 = (await client.post("/api/eval/team", json={"name": "team-cache-b"})).json()["api_key"]

    fake_prov.calls.clear()
    # Prime Team A cache
    r1 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {t1}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "What is the refund policy for damaged food?"}]},
    )
    assert r1.status_code == 200
    assert r1.headers["X-Tomato-Cache-Hit"] == "false"

    # Paraphrase by Team A -> semantic cache HIT
    r2 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {t1}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Tell me the refund rules for spoiled food?"}]},
    )
    assert r2.status_code == 200
    assert r2.headers["X-Tomato-Cache-Hit"] == "true"

    # Same prompt from Team B -> MISS (team isolation!)
    r3 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {t2}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "What is the refund policy for damaged food?"}]},
    )
    assert r3.status_code == 200
    assert r3.headers["X-Tomato-Cache-Hit"] == "false"

    # Entity guard: ORD-101 vs ORD-102 must NOT collide!
    await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {t1}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Check status of order ORD-101"}]},
    )
    r4 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {t1}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Check status of order ORD-102"}]},
    )
    assert r4.headers["X-Tomato-Cache-Hit"] == "false"


@pytest.mark.asyncio
async def test_prompts_evals_agent_observability_and_mcp(ctx):
    client, store, _, _ = ctx

    # Prompt registry + zero-deploy promotion
    pr = await client.post("/api/admin/prompts/refund_agent_system/promote", json={"version": 2})
    assert pr.status_code == 200
    assert pr.json()["prompt"]["active_version"] == 2

    # Eval run comparing v1 vs v2 across 2 models
    ds_res = await client.get("/api/admin/evals/datasets")
    ds_id = ds_res.json()["datasets"][0]["id"]
    run_res = await client.post(
        "/api/admin/evals/runs",
        json={
            "dataset_id": ds_id,
            "prompt_slug": "refund_agent_system",
            "versions": [1, 2],
            "models": ["groq/openai/gpt-oss-20b", "gemini/gemini-3.5-flash-lite"],
        },
    )
    assert run_res.status_code == 200
    await asyncio.sleep(0.15)
    runs = (await client.get("/api/admin/evals/runs")).json()["runs"]
    assert runs[0]["status"] == "completed"
    assert len(runs[0]["summary"]["comparisons"]) == 4

    # Reference Refund Agent (M8) executes tools & updates mock orders DB
    ag = await client.post("/api/agent/chat", json={"message": "Order ORD-101 arrived spilled, please refund me."})
    assert ag.status_code == 200
    data = ag.json()
    assert data["prompt_version"] == 2
    assert len(data["tool_calls"]) == 2
    assert store.orders["ORD-101"]["status"] == "refunded"

    await asyncio.sleep(0.05)
    obs = (await client.get("/api/admin/observability/metrics")).json()
    assert obs["total_requests"] >= 3
    assert "p50_latency_ms" in obs and "p95_latency_ms" in obs

    # Bonus MCP endpoint
    mcp_list = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert mcp_list.status_code == 200
    assert any(t["name"] == "which_team_spent_most" for t in mcp_list.json()["result"]["tools"])

    mcp_call = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "which_team_spent_most", "arguments": {}},
        },
    )
    assert mcp_call.status_code == 200
    assert "top_team" in mcp_call.json()["result"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_team_disable_enable_and_delete(ctx):
    client, _, _, _ = ctx

    tr = await client.post("/api/eval/team", json={"name": "temp-team"})
    assert tr.status_code == 200
    tid = tr.json()["team_id"]
    api_key = tr.json()["api_key"]

    # Disable team -> 403 team_disabled
    dis = await client.patch(f"/api/admin/teams/{tid}", json={"is_active": False})
    assert dis.status_code == 200
    assert dis.json()["team"]["is_active"] is False

    r_dis = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_dis.status_code == 403
    assert r_dis.json()["error"]["code"] == "team_disabled"

    # Re-enable team -> 200 OK
    en = await client.patch(f"/api/admin/teams/{tid}", json={"is_active": True})
    assert en.status_code == 200
    r_en = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_en.status_code == 200

    # Delete team -> 200 deleted, key now rejected with 401
    dl = await client.delete(f"/api/admin/teams/{tid}")
    assert dl.status_code == 200
    r_del = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_del.status_code == 401


@pytest.mark.asyncio
async def test_order_id_normalization_and_mcp_ask(ctx):
    client, store, _, _ = ctx
    assert (await store.get_order("ORD 102"))["order_id"] == "ORD-102"
    assert (await store.get_order("ord101"))["order_id"] == "ORD-101"
    assert (await store.get_order("103"))["order_id"] == "ORD-103"

    r = await client.post("/api/admin/mcp-ask", json={"question": "what is total spend?"})
    assert r.status_code == 200
    assert "answer" in r.json()
