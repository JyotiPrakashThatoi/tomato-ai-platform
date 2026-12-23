# Tomato AI Platform — LLM Gateway, Control Plane & Refund Agent

An internal AI platform for 40 product teams: OpenAI-compatible LLM gateway (`POST /v1/chat/completions`), policy routing & circuit-breaker failover, per-team ₹/token budgets & RPM limits, team-isolated semantic cache (`pgvector`), PII & JSON-schema guardrails, versioned prompt registry with eval runner, async Redis Streams tracing, a Refund-Resolution Agent, and an MCP server.

---

## Architecture

```text
Clients / Grader / Refund Agent
        │
        ▼
  [ Caddy HTTPS ]  (/v1/*, /api/*, /mcp ──▶ FastAPI Gateway, /* ──▶ Next.js UI)
        │
        ▼
  [ FastAPI Gateway (Data Plane — Hot Path) ]
    1. Bearer Auth & Per-Key RPM (Redis)
    2. Per-Team INR & Token Budget Check
    3. Guardrails: Blocked Topics + PII Redaction (EN + Hindi)
    4. Two-Tier Semantic Cache (L1 Redis + L2 pgvector + Entity Guard)
    5. Policy Router + Circuit Breaker + Retries + X-Tomato-Chaos Failover
    6. SSE Streaming / Tool Calls / JSON-Schema 1-Retry Repair
        │
        ├──(non-blocking XADD)──▶ [ Redis Streams ] ──▶ [ Python Worker ] ──▶ [ Postgres + pgvector ]
        │                                                 (Async Traces & Eval Runs)
        └──(optional G3 shadow)──▶ Candidate Model Comparison
```

---

## Features Implemented

### Mandatory (M1–M8)
- **M1 Gateway (`POST /v1/chat/completions`):** OpenAI-compatible chat completions, SSE streaming (`stream: true`), tool calls (`tools`, `tool_choice`), and per-team Bearer API keys across **Groq** and **Google Gemini**.
- **M2 Routing & Resilience:** `fastest`, `cheapest`, `best_quality` policies (`"model": "auto"` routes by team policy), retries with exponential backoff + jitter, Redis-backed circuit breaker (`CLOSED → OPEN → HALF_OPEN`), and `X-Tomato-Chaos: fail-provider=<name>` failover.
- **M3 Budgets & Limits:** Per-key RPM rate limits (HTTP `429` + `Retry-After`), per-team ₹ and token budgets (`429 budget_exceeded`), and exact provider token accounting (including streaming `stream_options: {"include_usage": true}`).
- **M4 Semantic Cache:** Two-tier cache (L1 Redis exact hash + L2 `pgvector` cosine search), configurable threshold & TTL, strict `team_id` isolation, entity/ID fingerprint guard, and hit-rate metrics.
- **M5 Guardrails:** PII redaction (phone, email, Aadhaar, PAN + Hindi/Devanagari bonus) before upstream LLM and before trace storage, per-team `blocked_topics`, and JSON-schema validation with 1 automatic repair retry.
- **M6 Prompt Registry & Evals:** Versioned `{{variable}}` templates, background eval runner comparing `v1` vs `v2` across 2 models on accuracy, latency, and cost (₹), and zero-deploy promotion.
- **M7 Observability:** Non-blocking Redis Stream trace pipeline, Postgres trace store, and Next.js dashboard showing p50/p95 latency, error rate, cache hit rate, and spend by team.
- **M8 Reference Agent:** Tomato Refund-Resolution Agent (`lookup_order`, `check_refund_eligibility`, `issue_refund`, `escalate_to_human`) over a mock `orders` database, calling only `/v1/chat/completions` with live-promoted prompts.

### Good-to-Have & Bonus
- **G1 Admin UI:** Next.js control plane for teams, keys, budgets, policies, prompts, evals, observability, and agent testing.
- **G2 Load Test (`loadtest/bench_50_streams.py`):** 50 concurrent SSE streams benchmark measuring pure gateway overhead.
- **G3 Shadow Traffic:** Configurable per-team `shadow_model` + `shadow_sample_rate` with side-by-side latency/cost comparisons.
- **Bonus — MCP Server (`/mcp` & `backend/mcp_server.py`):** Exposes `which_team_spent_most`, `get_platform_metrics`, `list_recent_errors`, `circuit_breaker_status`, and `promote_prompt`.
- **Bonus — Hindi PII Detection:** Normalizes Devanagari digits (`०-९`) and Hindi context keywords (`आधार`, `पैन`, `फ़ोन`, `मोबाइल`).
- **Bonus — A/B Routing:** Configurable weighted split (`ab_config`) with online latency/cost/error comparison.

---

## Walkthrough Architecture Notes

1. **Where the hot path ends:**
   The hot path ends immediately after sending the HTTP JSON response or final SSE `[DONE]` frame to the caller. Trace persistence and team spend updates are enqueued non-blockingly to Redis Stream `tomato:traces` (`XADD`) and persisted asynchronously by `app.worker`.
2. **How the circuit breaker opens and closes:**
   Stored in Redis (`cb:<provider>`). Starts `CLOSED`. After `CIRCUIT_BREAKER_THRESHOLD` (default 5) upstream 429/5xx/timeout failures within 60s, it transitions to `OPEN` for `CIRCUIT_BREAKER_COOLDOWN_SECONDS` (default 30s), fast-failing over to the next provider in `<1 ms`. After cooldown, the next request probes in `HALF_OPEN`: success resets to `CLOSED`, failure re-opens immediately. `X-Tomato-Chaos` simulates a per-request provider outage to trigger immediate fallback without poisoning global traffic.
3. **How the semantic cache avoids serving a wrong answer:**
   - Strictly scoped by `team_id` + `partition_key` (hash of system prompt + `response_format` + policy/model).
   - Bypasses whenever `tools` are present, conversation contains tool messages, or `temperature > 0.3`.
   - **Entity/ID guard:** Extracts order IDs, numbers, and codes (`ORD-101` vs `ORD-102`) into `entities_key` and requires an exact entity match before accepting cosine similarity.
4. **What breaks first at 10x traffic:**
   Single-node EC2 Postgres write IOPS / connection pool saturation and single-process Redis/Gateway CPU. Scaling path: (a) stateless horizontally scaled FastAPI gateway instances behind an ALB, (b) ClickHouse/TimescaleDB + batched `COPY`/bulk inserts in multiple `worker` replicas for traces, (c) dedicated Redis cluster + RDS Postgres with read replicas, and (d) local ONNX/dedicated embedding microservice so cache lookups stay `<10 ms`.

---

## Local Development & Tests

```bash
# Backend tests (offline integration suite using MemoryStore + FakeRedis + deterministic provider sim)
backend\.venv\Scripts\python.exe -m pytest -c backend\pytest.ini backend\tests -v

# Run API server locally
cd backend
..\backend\.venv\Scripts\uvicorn.exe app.main:app --reload --port 8000

# Run Frontend locally
cd frontend
npm run dev
```

---

## G2 Load Test (50 Concurrent SSE Streams)

```bash
# Run against live deployment (ENABLE_MOCK_PROVIDER=true temporarily to isolate pure gateway overhead)
python loadtest/bench_50_streams.py --url https://tomato-ai.duckdns.org --teams 40 --concurrency 50 --model mock-fast
```
Live OCI production benchmark (`https://tomato-ai.duckdns.org`, **40 distinct concurrent teams**, **50 concurrent SSE streams**, real PostgreSQL + Redis + FastAPI `--workers 2` + Caddy HTTPS, `50/50` succeeded):
- **Distinct Teams:** `40`
- **Concurrency:** `50` SSE streams (`355.84 ms` total wall time)
- **Gateway Overhead p50:** `1.34 ms`
- **Gateway Overhead p95:** `4.05 ms` *(target: `<50 ms`)*
- **Client End-to-End TTFB p50 / p95 (over internet HTTPS):** `219.4 ms` / `322.79 ms`

---

## AWS EC2 Deployment (Single Live HTTPS URL)

1. Provision an Ubuntu EC2 instance (`t3.small` or `t3.medium`), open ports `22`, `80`, `443` in the Security Group.
2. Point a free DuckDNS domain (e.g. `tomato-ai.duckdns.org`) to the EC2 public IP.
3. Install Docker & Docker Compose on EC2, clone this public repo, and create `.env` from `.env.example` (setting `GROQ_API_KEY`, `GEMINI_API_KEY`, `ENABLE_EVAL_HOOKS=true`, `DOMAIN_NAME=tomato-ai.duckdns.org`).
4. Start the full stack:
   ```bash
   cd deploy
   sudo docker compose --env-file ../.env up -d --build
   ```
5. Verify live URL:
   - Dashboard: `https://tomato-ai.duckdns.org/`
   - Providers hook: `curl https://tomato-ai.duckdns.org/api/eval/providers`
