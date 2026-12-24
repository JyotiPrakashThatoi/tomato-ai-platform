# Tomato AI Platform — System Architecture & Walkthrough Guide

This document explains how every service in the Tomato AI Platform works, where the hot path ends, and how the codebase maps to requirements **M1–M8**, **G1–G3**, and **Bonus** features.

---

## 1. High-Level Topology

```text
                      ┌──────────────────────────────────────────┐
                      │  External Clients / Evaluators / Agents  │
                      │  (OpenAI SDK, curl, Antigravity/VS Code) │
                      └─────────────────────┬────────────────────┘
                                            │ HTTPS (:443)
                                            ▼
                      ┌──────────────────────────────────────────┐
                      │      Caddy 2 Reverse Proxy (TLS/HTTP3)   │
                      │  • /v1/*, /api/*, /mcp, /health ──▶ :8000│
                      │  • /* (UI)                      ──▶ :3000│
                      └───────────┬─────────────────┬────────────┘
                                  │                 │
         ┌────────────────────────▼──┐           ┌──▼─────────────────────────┐
         │   FastAPI Gateway (:8000) │           │   Next.js Control Plane    │
         │   backend/app/main.py     │           │   frontend/src/app/        │
         │   (2 Uvicorn workers)     │           │   (Observability, Teams,   │
         └──────┬─────────────┬──────┘           │    Prompts/Evals, Agent)   │
                │             │                  └────────────────────────────┘
       Hot Path │             │ Non-blocking XADD (`tomato:traces` / `tomato:evals`)
                ▼             ▼
   ┌────────────────┐   ┌───────────────────────────────┐
   │  Groq / Gemini │   │          Redis 7              │
   │  (OpenAI APIs) │   │  • rl:<key_id>:<min> (RPM)    │
   └────────────────┘   │  • cb:<provider> (Breaker)    │
                        │  • l1cache:<sha256> (Exact)   │
                        │  • prompt:<slug>:active       │
                        │  • Streams: tomato:traces,    │
                        │             tomato:evals      │
                        └───────────────┬───────────────┘
                                        │ XREADGROUP (`app.worker`)
                                        ▼
                        ┌───────────────────────────────┐
                        │   Python Worker (app.worker)  │
                        │   • Batch trace persistence   │
                        │   • Team ₹ / token accounting │
                        │   • Background eval runs      │
                        └───────────────┬───────────────┘
                                        │
                                        ▼
                        ┌───────────────────────────────┐
                        │  PostgreSQL 16 + pgvector     │
                        │  • teams, api_keys            │
                        │  • prompts, prompt_versions   │
                        │  • eval_datasets, eval_runs   │
                        │  • semantic_cache (vector 384)│
                        │  • traces, shadow_comparisons │
                        │  • orders, refund_tickets     │
                        └───────────────────────────────┘
```

---

## 2. Request Lifecycle & Where the Hot Path Ends

Inside `_run_gateway_completion()` ([`backend/app/main.py`](backend/app/main.py)), every `POST /v1/chat/completions` request follows this deterministic pipeline:

1. **Auth & Team Status (`401` / `403`):** SHA-256 hashes the Bearer key and joins `api_keys` + `teams` in Postgres ([`backend/app/db.py`](backend/app/db.py)). Disabled teams return `403 team_disabled`; revoked/invalid keys return `401`.
2. **Rate Limit & Budget Gate (`429`):**
   * Redis fixed 60-second window (`rl:<key_id>:<unix_minute>`) checks per-key RPM (`check_rate_limit()` in [`backend/app/redis_client.py`](backend/app/redis_client.py)).
   * Pre-request budget check rejects with `429 budget_exceeded` if `spent_inr >= budget_inr` or `tokens_used >= token_budget`.
3. **Input Guardrails ([`backend/app/guardrails.py`](backend/app/guardrails.py)):**
   * `check_blocked_topics()` rejects violating prompts with `400 content_policy_violation`.
   * `redact_messages()` masks phones, emails, Aadhaar, PAN, and Hindi/Devanagari-digit PII (`०-९` + context keywords like `आधार`, `पैन`, `फ़ोन`) **before** the cache, upstream provider, or trace logs ever see them.
4. **Two-Tier Semantic Cache ([`backend/app/semantic_cache.py`](backend/app/semantic_cache.py)):**
   * Eligible only when `cache_enabled=True`, no `tools` / tool messages are present, `temperature <= 0.3`, and `X-Tomato-Cache != bypass`.
   * **Tier 1:** Exact normalized prompt hash in Redis (`l1cache:<sha256>`, `<1 ms`).
   * **Tier 2:** 384-dim embedding similarity search in Postgres `pgvector`, strictly filtered by `team_id`, `partition_key`, `entities_key`, and `expires_at > NOW()`.
   * On hit: returns cached JSON or streams synthetic OpenAI SSE chunks with `cost_inr = 0.0` and `X-Tomato-Cache-Hit: true`.
5. **Routing, Chaos, Retries & Circuit Breaker ([`backend/app/router.py`](backend/app/router.py)):**
   * `build_candidate_chain()` resolves `"model": "auto"` (or unknown names) using the team's `routing_policy` (`fastest`, `cheapest`, `best_quality`, `ab_test`) from [`backend/app/config.py`](backend/app/config.py).
   * `X-Tomato-Chaos: fail-provider=<name>` forces a per-request simulated outage on that provider without poisoning the global circuit breaker.
   * For each candidate, checks Redis circuit breaker state (`CLOSED` / `OPEN` / `HALF_OPEN`), retries retryable `429`/`5xx`/timeouts with exponential backoff + jitter, and fails over to the next candidate.
6. **Streaming / Schema Validation & Repair ([`backend/app/providers.py`](backend/app/providers.py)):**
   * **Streaming (`stream: true`):** `open_stream_with_fallback()` fails over before the first byte; passes `stream_options: {"include_usage": true}` to capture exact token usage in the final SSE chunk.
   * **Non-streaming (`response_format`):** `validate_json_schema()` validates JSON objects/schemas and performs **1 automatic repair retry** if validation fails.
7. **Hot Path Boundary (End of Hot Path):**
   * **The hot path ends the instant the JSON response or final `data: [DONE]` SSE chunk is sent to the client.**
   * `spawn_inline_trace_task()` ([`backend/app/traces.py`](backend/app/traces.py)) executes a non-blocking `XADD tomato:traces` to Redis Streams. The client never waits on Postgres `INSERT` or team spend updates.
   * Optional **G3 Shadow Traffic** (`_run_shadow_traffic`) fires asynchronously via `asyncio.create_task()` and writes side-by-side comparisons to `shadow_comparisons`.

---

## 3. Circuit Breaker State Machine

Managed in Redis (`cb:<provider>` and `cb_fail:<provider>`) by `RedisManager` ([`backend/app/redis_client.py`](backend/app/redis_client.py)):

```text
               failures >= threshold (5 in 60s)
  ┌────────┐ ────────────────────────────────────▶ ┌────────┐
  │ CLOSED │                                       │  OPEN  │ (fast-fails in <1 ms)
  └────────┘ ◀──────────────────────────────────── └────────┘
       ▲               probe succeeds                  │
       │                                               │ cooldown elapsed (30s)
       │         ┌───────────┐                         │
       └─────────│ HALF_OPEN │ ◀───────────────────────┘
                 └───────────┘
                       │ probe fails
                       └──────────▶ back to OPEN
```

* Manual recovery is also exposed via `POST /api/admin/circuit-breakers/{provider}/reset` and the **Observability** UI.

---

## 4. Semantic Cache Safety (Preventing Wrong Answers)

Four independent guards stop the cache from returning a false positive:
1. **Team Isolation:** Every lookup filters strictly on `WHERE team_id = $1` so one product team never receives another team's answers.
2. **Partition Key:** `partition_key = sha256(system_prompt || response_format || policy_or_model)` ensures changing a system prompt or JSON schema never reuses stale answers.
3. **Entity / ID Fingerprint Guard:** `extract_entities_fingerprint()` extracts order IDs and numeric literals (`ORD-101` vs `ORD-102`). Even at `0.99` cosine similarity, mismatched entities force a cache miss.
4. **Non-Determinism & Tool Bypass:** Requests with `tools`, prior `tool` turns, or `temperature > 0.3` bypass the cache completely.

---

## 5. Prompt Registry, Evals & Reference Agent

* **Prompt Registry ([`backend/app/prompts.py`](backend/app/prompts.py)):** Prompts (`prompts` + `prompt_versions`) support `{{variable}}` templates and Redis-cached active lookup (`prompt:<slug>:active`, 60s TTL). `POST /api/admin/prompts/{slug}/promote` updates `active_version` in Postgres and deletes the Redis key immediately — zero-deploy live promotion.
* **Eval Runner ([`backend/app/evals.py`](backend/app/evals.py)):** `POST /api/admin/evals/runs` enqueues onto Redis Stream `tomato:evals`. The background worker runs `(prompt_versions × models × dataset_cases)` pinned to each evaluated model, using `_EvalOrderSandbox` so tool-calling evals never mutate live `orders`, scoring accuracy (with Unicode hyphen normalization), latency, and ₹ cost.
* **Reference Refund Agent ([`backend/app/agent.py`](backend/app/agent.py)):** Uses `refund_agent_system` from the Prompt Registry and calls **only** the gateway (`tmt_refund_agent_key_001`) with 4 tools (`lookup_order`, `check_refund_eligibility`, `issue_refund`, `escalate_to_human`) over `orders` and `refund_tickets`. `normalize_order_id()` maps inputs like `"ORD 102"` or `"102"` to `"ORD-102"`.

---

## 6. MCP Server (`/mcp` & `backend/mcp_server.py`)

* **Streamable HTTP (`POST /mcp`):** Implements JSON-RPC 2.0 (`initialize` protocol `2025-03-26`, `notifications/initialized` → `202`, `tools/list`, `tools/call`).
* **Tools:** `which_team_spent_most`, `get_platform_metrics`, `list_recent_errors`, `circuit_breaker_status`, `promote_prompt`.
* **Natural-Language Assistant (`POST /api/admin/mcp-ask`):** Lets managers query metrics/spend in plain English from the web UI by passing `/mcp` tools to the gateway LLM.
* **Stdio Bridge ([`backend/mcp_server.py`](backend/mcp_server.py)):** Forwards stdin/stdout JSON-RPC lines to `TOMATO_GATEWAY_URL/mcp`.

---

## 7. Data Model (PostgreSQL + `pgvector` & Redis)

Defined in [`backend/app/schema.sql`](backend/app/schema.sql) and [`backend/app/redis_client.py`](backend/app/redis_client.py):

### PostgreSQL Tables
| Table | Purpose | Key Columns |
|---|---|---|
| `teams` | Multi-tenant config, budgets, policies, shadow & A/B config | `id`, `name`, `routing_policy`, `rpm_limit`, `budget_inr`, `spent_inr`, `token_budget`, `tokens_used`, `blocked_topics`, `cache_threshold`, `cache_ttl_seconds`, `shadow_model`, `ab_config`, `is_active` |
| `api_keys` | Per-team hashed Bearer keys (`ON DELETE CASCADE`) | `id`, `team_id`, `key_hash`, `key_prefix`, `raw_hint`, `rpm_override`, `is_active` |
| `prompts` | Active prompt pointer for zero-deploy promotion | `slug` (PK), `description`, `active_version`, `updated_at` |
| `prompt_versions` | Immutable versioned prompt templates + `{{vars}}` | `id`, `slug`, `version`, `template`, `variables` |
| `eval_datasets` | Evaluation test suites with cases & expected keywords/schemas | `id`, `name`, `cases` (JSONB) |
| `eval_runs` | Background evaluation job state, summary metrics, per-case results | `id`, `dataset_id`, `prompt_slug`, `versions`, `models`, `status`, `summary`, `results` |
| `semantic_cache` | Team-isolated semantic cache with 384-d vectors | `id`, `team_id`, `partition_key`, `entities_key`, `embedding vector(384)`, `response_json`, `expires_at` |
| `traces` | Async observability records (PII-redacted previews) | `id`, `team_id`, `route`, `provider`, `model`, `prompt_tokens`, `completion_tokens`, `cost_inr`, `latency_ms`, `cache_hit`, `fallback_used`, `pii_redacted_count`, `status_code` |
| `shadow_comparisons` | G3 primary vs shadow latency, cost, and output previews | `id`, `trace_id`, `primary_model`, `shadow_model`, `primary_latency_ms`, `shadow_latency_ms` |
| `orders` / `refund_tickets` | M8 mock orders DB and refund/escalation audit log | `order_id`, `amount_inr`, `status`, `eligible_for_refund` / `action`, `refund_amount_inr` |

### Redis Keyspace
* `rl:<key_id>:<minute_bucket>` — Fixed 60s RPM rate-limit counter (`INCR` + `EXPIRE 65`)
* `cb:<provider>` & `cb_fail:<provider>` — Circuit breaker state hash (`CLOSED`/`OPEN`/`HALF_OPEN`) and rolling failure window
* `l1cache:<sha256>` & `emb:<mode>:<sha256>` — Tier-1 exact cache & cached embeddings
* `prompt:<slug>:active` — Active prompt cache (60s TTL, invalidated immediately on promote)
* `tomato:traces` & `tomato:evals` — Redis Streams consumed via `XREADGROUP` by `app.worker`

---

## 8. Architectural Trade-offs

1. **PostgreSQL + `pgvector` for Traces & Vectors vs. Dedicated ClickHouse + Qdrant:**
   * *Choice:* Unified Postgres + `pgvector` for control plane, semantic cache, and traces (`PERCENTILE_CONT` for p50/p95).
   * *Trade-off:* Dramatically simpler operations and zero data drift across 2 datastores (Postgres + Redis) vs. needing to offload `traces` to ClickHouse and add an HNSW index at >100k RPM.
2. **Redis Fixed-Window RPM vs. Sliding-Window Lua Script:**
   * *Choice:* Atomic Redis pipeline (`INCR` + `EXPIRE 65`) per 60s bucket.
   * *Trade-off:* Sub-millisecond overhead and zero Lua compatibility issues, with minor 2x burst possibility across a minute boundary.
3. **Hybrid Local Feature-Hashed + Optional Gemini Embeddings vs. Mandatory Remote Embeddings:**
   * *Choice:* Pluggable `EMBEDDING_MODE=local|gemini` with Redis embedding caching.
   * *Trade-off:* Local mode keeps G2 gateway overhead at `4.05 ms` p95 with zero external embedding quota risk; Gemini mode provides deeper semantic recall at higher first-miss latency.
4. **Per-Request `X-Tomato-Chaos` Isolation vs. Tripping Global Circuit Breaker:**
   * *Choice:* `X-Tomato-Chaos` forces simulated failure for that request only, while real upstream `429`/`5xx`/timeout failures trip the shared Redis circuit breaker.
   * *Trade-off:* Prevents a single chaos test request from disrupting unrelated concurrent teams while still proving real resilience and automatic failover.
5. **Single-VM Docker Compose + Caddy vs. Multi-Service Kubernetes/Managed DBs:**
   * *Choice:* 6 containers on one OCI ARM64 VM (`2 OCPU / 12 GB RAM`) with Caddy auto-HTTPS.
   * *Trade-off:* `<1 ms` container-to-container DB/Redis latency and \$0 cost, at the expense of single-node availability (solved horizontally in Section 9).

---

## 9. What Breaks First at 10x Traffic & Scaling Path

1. **First bottlenecks at 10x:**
   * **Single-VM Postgres write IOPS & connection saturation** (`traces` inserts + `teams` usage updates + `semantic_cache` vector scans).
   * **Per-request Postgres auth lookup (`get_team_by_api_key`)** on the hot path before hitting providers.
   * **Local embedding CPU contention** if `EMBEDDING_MODE=gemini` or heavy local model inference is enabled at high miss rates.
2. **How to scale 10x+:**
   * Cache validated `api_key_hash → team` metadata in Redis (15s TTL, invalidated on `PATCH`/`DELETE` team) to remove Postgres completely from the gateway hot path.
   * Scale stateless FastAPI gateway containers horizontally behind a load balancer / Nginx upstream.
   * Move `traces` from Postgres to **ClickHouse** and batch `XREADGROUP` inserts in multiple `app.worker` replicas.
   * Move Redis to a managed **Redis Cluster** and use read replicas / dedicated `pgvector` HNSW index (`CREATE INDEX ... USING hnsw (embedding vector_cosine_ops)`) for semantic cache.
