# Tomato AI Platform — LLM Gateway, Control Plane & Refund Agent

An internal AI platform for 40 product teams: OpenAI-compatible LLM gateway (`POST /v1/chat/completions`), policy routing & circuit-breaker failover, per-team ₹/token budgets & RPM limits, team-isolated semantic cache (`pgvector`), PII & JSON-schema guardrails, versioned prompt registry with eval runner, async Redis Streams tracing, a Refund-Resolution Agent, and an MCP server.

---

## Architecture

See **[ARCHITECTURE.md](ARCHITECTURE.md)** for the full system architecture, request lifecycle, circuit breaker state machine, semantic cache safety guards, and 10x scaling plan.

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
| ID | Requirement | Status | Implementation |
|---|---|---|---|
| M1 | OpenAI-compatible Gateway (`POST /v1/chat/completions`, SSE, tools, per-team keys) | ✅ Done & Live | `backend/app/main.py`, `providers.py` |
| M2 | Routing (`cheapest`, `fastest`, `best_quality`, `auto`), fallback, CB, `X-Tomato-Chaos` | ✅ Done & Live | `backend/app/router.py`, `redis_client.py` |
| M3 | Per-team INR/token budgets, per-key RPM `429`s, provider token accounting | ✅ Done & Live | `backend/app/main.py`, `config.py` |
| M4 | Team-isolated semantic cache (`pgvector`, threshold, TTL, hit-rate, entity guard) | ✅ Done & Live | `backend/app/semantic_cache.py` |
| M5 | Guardrails: PII redaction (phone, email, Aadhaar, PAN), blocked topics, JSON schema repair | ✅ Done & Live | `backend/app/guardrails.py` |
| M6 | Versioned prompt registry (`{{vars}}`), eval runs (`v1` vs `v2` × 2 models), live promote | ✅ Done & Live | `backend/app/prompts.py`, `evals.py` |
| M7 | Async trace pipeline (`Redis Streams → Postgres`), dashboard (p50/p95, errors, spend) | ✅ Done & Live | `backend/app/traces.py`, `worker.py`, `ObservabilityTab.tsx` |
| M8 | Reference Refund Agent with tools over mock `orders` DB via gateway only | ✅ Done & Live | `backend/app/agent.py`, `AgentLabTab.tsx` |

### Good-to-Have & Bonus
| ID | Feature | Status | Implementation |
|---|---|---|---|
| G1 | Admin UI for teams, keys, budgets, policies, prompts, evals | ✅ Done & Live | `frontend/src/components/*` |
| G2 | Load test (50 concurrent SSE streams, gateway overhead p95 < 50 ms) | ✅ Done (`4.05 ms` p95) | `loadtest/bench_50_streams.py` |
| G3 | Shadow traffic (`shadow_model`, `shadow_sample_rate`) & comparisons | ✅ Done & Live | `backend/app/main.py` (`_run_shadow_traffic`) |
| Bonus | Streamable HTTP & Stdio MCP server + natural-language Ask MCP | ✅ Done & Live | `/mcp`, `/api/admin/mcp-ask`, `backend/mcp_server.py` |
| Bonus | Hindi / Devanagari PII detection (`०-९` + Hindi context words) | ✅ Done & Live | `backend/app/guardrails.py` |
| Bonus | A/B routing with online latency/cost/error comparison | ✅ Done & Live | `backend/app/router.py`, `db.py` |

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
   Single-node VM Postgres write IOPS / connection pool saturation and single-process Redis/Gateway CPU. Scaling path: (a) stateless horizontally scaled FastAPI gateway instances behind a load balancer, (b) ClickHouse/TimescaleDB + batched `COPY`/bulk inserts in multiple `worker` replicas for traces, (c) managed Redis cluster + Postgres with read replicas, and (d) local ONNX/dedicated embedding microservice so cache lookups stay `<10 ms`.

---

## Local Development & Tests

```bash
# Backend integration tests (9 tests: routing, chaos, CB, 429s, EN+Hindi PII, schema repair, cache, evals, agent, team lifecycle, MCP)
backend\.venv\Scripts\python.exe -m pytest -c backend\pytest.ini backend\tests -v

# Run API server locally
cd backend
..\backend\.venv\Scripts\uvicorn.exe app.main:app --reload --port 8000

# Run Frontend locally (also verify production build with `npm run build`)
cd frontend
npm run dev
```

### Key API Endpoints & Pricing Model
* **Data Plane:** `POST /v1/chat/completions` (`Authorization: Bearer <key>`, `stream: true`, `tools`, `response_format`, `X-Tomato-Chaos: fail-provider=<name>`, `X-Tomato-Cache: bypass`)
* **Automated Eval Hooks (`ENABLE_EVAL_HOOKS=true`):**
  * `POST /api/eval/team` (optional `rpm`, `budget_inr`, `blocked_topics`) → `{"api_key", "team_id", "team_name"}`
  * `GET /api/eval/providers` → `{"providers": ["groq", "gemini"]}`
* **Control Plane & Agent:** `/api/admin/teams` (`GET`, `POST`, `PATCH`, `DELETE`), `/api/admin/keys/{key_id}` (`PATCH`, `DELETE`), `/api/admin/prompts` + `/promote`, `/api/admin/evals/runs`, `/api/admin/observability/*`, `/api/agent/chat`, `/api/admin/mcp-ask`
* **INR Usage Billing (`MODEL_PRICING_INR_PER_1M`):** Tracks simulated production INR spend (`openai/gpt-oss-20b`: ₹6.38/₹25.50 per 1M in/out; `gemini-3.5-flash-lite`: ₹8.50/₹34.00 per 1M in/out; ₹0 on cache hits) using provider token counts (`stream_options.include_usage` on SSE).
* **Live Eval Run (`refund-eval-v1`, `v1` vs `v2`):** `v1` scored `75%` (`3/4`) on `gemini-3.5-flash-lite` (`5050 ms` avg) vs `v2` **`100%` (`4/4`)** (`4085 ms` avg), while `groq/openai/gpt-oss-20b` averaged `496–1345 ms` at lower cost.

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

## Live Deployment (Oracle Cloud Infrastructure + Docker Compose + Caddy HTTPS)

Deployed live at **`https://tomato-ai.duckdns.org`** on an OCI Always Free Ubuntu ARM64 VM (`VM.Standard.A1.Flex`, 2 OCPU, 12 GB RAM):

1. Provision an Ubuntu VM (`2 OCPU / 12 GB RAM`), open TCP ports `22`, `80`, and `443` in the OCI VCN Security List **and** insert `iptables` ACCEPT rules for `80`/`443` above the default OCI `REJECT` rule (`netfilter-persistent save`).
2. Point DuckDNS (`tomato-ai.duckdns.org`) to the VM's public IPv4 address.
3. Run `bash deploy/setup-vm.sh` to install Docker & Compose (plus 2 GB swap), create `.env` from `.env.example` (setting `GROQ_API_KEY`, `GEMINI_API_KEY`, `ENABLE_EVAL_HOOKS=true`, `DOMAIN_NAME=tomato-ai.duckdns.org`).
4. Start the full 6-container stack (`postgres` with `pgvector`, `redis`, `backend`, `worker`, `frontend`, `caddy`):
   ```bash
   cd deploy
   sudo docker compose --env-file ../.env up -d --build
   ```
5. Verify live URL:
   - Dashboard: `https://tomato-ai.duckdns.org/`
   - Providers hook: `curl https://tomato-ai.duckdns.org/api/eval/providers`
   - End-to-end check: `python loadtest/verify_live.py --url https://tomato-ai.duckdns.org`

---

## Connecting Coding Agents & Managers via MCP (`/mcp`)

The live server exposes Streamable HTTP JSON-RPC 2.0 at **`https://tomato-ai.duckdns.org/mcp`** with 5 tools:
`which_team_spent_most`, `get_platform_metrics`, `list_recent_errors`, `circuit_breaker_status`, and `promote_prompt`.

* **Antigravity** (`~/.gemini/config/mcp_config.json` or **Additional Options `...` → MCP Servers**):
  ```json
  {
    "mcpServers": {
      "tomato-ai": { "url": "https://tomato-ai.duckdns.org/mcp" }
    }
  }
  ```
* **Claude Code** (already configured in [`.mcp.json`](.mcp.json), or run):
  ```bash
  claude mcp add --transport http tomato-ai https://tomato-ai.duckdns.org/mcp
  ```
* **VS Code** (already configured in [`.vscode/mcp.json`](.vscode/mcp.json)):
  ```json
  {
    "servers": {
      "tomato-ai": { "type": "http", "url": "https://tomato-ai.duckdns.org/mcp" }
    }
  }
  ```
* **Cursor** (`.cursor/mcp.json`):
  ```json
  {
    "mcpServers": {
      "tomato-ai": { "url": "https://tomato-ai.duckdns.org/mcp" }
    }
  }
  ```
* **Stdio Bridge (Claude Desktop / local stdio):** `python backend/mcp_server.py` with `TOMATO_GATEWAY_URL=https://tomato-ai.duckdns.org`.

---

## Test Logins & Seeded Demo Keys

The dashboard (`https://tomato-ai.duckdns.org/`) is open for immediate evaluation (no login gate). Pre-seeded API keys for gateway testing:
* **Platform Admin Team (`platform-admin`):** `tmt_admin_demo_key_001` (used by Gateway Lab probes)
* **Refund Agent Team (`refund-agent`):** `tmt_refund_agent_key_001` (used by M8 Refund Agent)
* **Automated Eval Provisioning:** `POST /api/eval/team` creates an isolated team and returns a fresh `tmt_...` API key.
* **Mock Orders for Refund Agent:** `ORD-101` (eligible, ₹540), `ORD-102` (>7 days expired, ₹280), `ORD-103` (>₹1000 escalation, ₹1850), `ORD-104` (already refunded, ₹360), `ORD-105` (in transit, ₹920).

---

## AI Usage Log

Built by Jyoti Prakash Thatoi using **Antigravity (Gemini)** as an AI engineering pair programmer across 3 days (Dec 22–24):
* **Design & Planning:** Co-designed the FastAPI + Redis Streams + Postgres/`pgvector` + Next.js + Caddy architecture, schema, and zero-card OCI deployment topology.
* **Code Generation & Iteration:** Scaffolded backend modules, Next.js tabs, Docker Compose setup, and `pytest` integration tests; verified and fixed live model IDs (`openai/gpt-oss-20b`, `gemini-3.5-flash-lite`), OCI `iptables` ordering, Caddy `/mcp` path routing, eval tool sandboxing, team disable/delete endpoints, and order ID normalization.
* **Verification & Review:** Reviewed every module manually, ran `9/9` pytest integration tests, verified live end-to-end checks (`loadtest/verify_live.py`), and executed the 40-team / 50-stream G2 benchmark against the live HTTPS endpoint.
