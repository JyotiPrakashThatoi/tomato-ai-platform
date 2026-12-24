from __future__ import annotations

import hashlib
import json
import math
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import asyncpg
from pgvector.asyncpg import register_vector


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def generate_api_key() -> str:
    return f"tmt_{secrets.token_urlsafe(24)}"


def normalize_order_id(order_id: str) -> str:
    raw = " ".join(order_id.strip().upper().split())
    if raw.isdigit():
        return f"ORD-{raw}"
    if raw.startswith("ORD") and "-" not in raw:
        rest = raw[3:].strip(" _")
        if rest:
            return f"ORD-{rest}"
    return raw.replace(" ", "-")


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


class BaseStore:
    async def init(self) -> None: ...
    async def close(self) -> None: ...


class PostgresStore(BaseStore):
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self.pool: asyncpg.Pool | None = None

    async def _init_conn(self, conn: asyncpg.Connection) -> None:
        await register_vector(conn)

    async def init(self) -> None:
        # Create pool first without vector codec in case extension isn't created yet.
        # Use a PostgreSQL advisory lock so concurrent workers/containers never race on DDL or seeding.
        tmp_pool = await asyncpg.create_pool(self.database_url, min_size=1, max_size=4)
        schema_sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        async with tmp_pool.acquire() as conn:
            await conn.execute("SELECT pg_advisory_lock(987654321)")
            try:
                await conn.execute(schema_sql)
            finally:
                await conn.execute("SELECT pg_advisory_unlock(987654321)")
        await tmp_pool.close()

        self.pool = await asyncpg.create_pool(
            self.database_url,
            min_size=2,
            max_size=20,
            init=self._init_conn,
        )
        async with self.pool.acquire() as conn:
            await conn.execute("SELECT pg_advisory_lock(987654322)")
            try:
                await self._seed_defaults()
            finally:
                await conn.execute("SELECT pg_advisory_unlock(987654322)")

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()
            self.pool = None

    async def _seed_defaults(self) -> None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            existing = await conn.fetchval("SELECT COUNT(*) FROM teams")
            if existing == 0:
                await self._insert_team_with_fixed_key(
                    conn,
                    name="platform-admin",
                    raw_key="tmt_admin_demo_key_001",
                    routing_policy="fastest",
                    rpm_limit=120,
                    budget_inr=1000.0,
                )
                await self._insert_team_with_fixed_key(
                    conn,
                    name="refund-agent",
                    raw_key="tmt_refund_agent_key_001",
                    routing_policy="fastest",
                    rpm_limit=120,
                    budget_inr=500.0,
                )

            p_count = await conn.fetchval("SELECT COUNT(*) FROM prompts")
            if p_count == 0:
                await self._seed_prompts_and_evals_pg(conn)

            o_count = await conn.fetchval("SELECT COUNT(*) FROM orders")
            if o_count == 0:
                await self._seed_orders_pg(conn)

    async def _insert_team_with_fixed_key(
        self,
        conn: asyncpg.Connection,
        name: str,
        raw_key: str,
        routing_policy: str,
        rpm_limit: int,
        budget_inr: float,
    ) -> None:
        team_id = uuid.uuid4()
        key_id = uuid.uuid4()
        await conn.execute(
            """
            INSERT INTO teams (id, name, routing_policy, rpm_limit, budget_inr)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (name) DO NOTHING
            """,
            team_id,
            name,
            routing_policy,
            rpm_limit,
            budget_inr,
        )
        tid = await conn.fetchval("SELECT id FROM teams WHERE name = $1", name)
        await conn.execute(
            """
            INSERT INTO api_keys (id, team_id, key_hash, key_prefix, raw_hint, label)
            VALUES ($1, $2, $3, $4, $5, 'default')
            ON CONFLICT (key_hash) DO NOTHING
            """,
            key_id,
            tid,
            hash_api_key(raw_key),
            raw_key[:10],
            raw_key[-4:],
        )

    async def _seed_prompts_and_evals_pg(self, conn: asyncpg.Connection) -> None:
        v1 = (
            "You are Tomato's helpful customer support refund assistant for {{brand}}. "
            "Use the available tools to check the customer's order and help with refunds politely."
        )
        v2 = (
            "You are Tomato's senior refund-resolution specialist for {{brand}}. "
            "Always follow these exact rules:\n"
            "1. Call lookup_order first before making any decision.\n"
            "2. Call check_refund_eligibility to verify policy compliance.\n"
            "3. Auto-issue refunds only when eligible=true and amount_inr <= 1000.\n"
            "4. Escalate high-value (>1000 INR) or disputed orders using escalate_to_human.\n"
            "5. Never repeat personal phone numbers, Aadhaar, or PAN in your reply. Be concise."
        )
        await conn.execute(
            "INSERT INTO prompts (slug, description, active_version) VALUES ($1, $2, 1) ON CONFLICT (slug) DO NOTHING",
            "refund_agent_system",
            "System prompt for Tomato Refund-Resolution Agent",
        )
        for ver, tpl in [(1, v1), (2, v2)]:
            await conn.execute(
                """
                INSERT INTO prompt_versions (id, slug, version, template, variables)
                VALUES ($1, $2, $3, $4, $5::jsonb)
                ON CONFLICT (slug, version) DO NOTHING
                """,
                uuid.uuid4(),
                "refund_agent_system",
                ver,
                tpl,
                json.dumps(["brand"]),
            )
        ds_cases = [
            {
                "id": "case-1",
                "input": "My biryani order ORD-101 arrived spilled and cold. Can I get a refund?",
                "variables": {"brand": "Tomato Food"},
                "expected_keywords": ["ORD-101", "refund"],
            },
            {
                "id": "case-2",
                "input": "Please refund order ORD-102, delivered 10 days ago.",
                "variables": {"brand": "Tomato Food"},
                "expected_keywords": ["ORD-102", "not eligible"],
            },
            {
                "id": "case-3",
                "input": "Order ORD-103 worth 1850 INR had missing items. Need refund.",
                "variables": {"brand": "Tomato Food"},
                "expected_keywords": ["escalat", "ORD-103"],
            },
            {
                "id": "case-4",
                "input": "Check refund status for ORD-104.",
                "variables": {"brand": "Tomato Food"},
                "expected_keywords": ["ORD-104", "already"],
            },
        ]
        await conn.execute(
            """
            INSERT INTO eval_datasets (id, name, description, cases)
            VALUES ($1, $2, $3, $4::jsonb)
            ON CONFLICT (name) DO NOTHING
            """,
            uuid.uuid4(),
            "refund-eval-v1",
            "Core refund policy accuracy and escalation benchmark",
            json.dumps(ds_cases),
        )

    async def _seed_orders_pg(self, conn: asyncpg.Connection) -> None:
        now = _now()
        orders = [
            ("ORD-101", "Aarav Sharma", "+91-9876543210", "Hyderabadi Chicken Biryani x2", 540.0, "delivered", now - timedelta(hours=2), "Spilled packaging", True),
            ("ORD-102", "Priya Nair", "+91-9811122233", "Masala Dosa Combo", 280.0, "delivered", now - timedelta(days=9), "Cold food", False),
            ("ORD-103", "Rohan Verma", "+91-9900112233", "Party Pizza & Sides Box", 1850.0, "delivered", now - timedelta(hours=1), "2 pizzas missing", True),
            ("ORD-104", "Sneha Iyer", "+91-9765432109", "Paneer Tikka Bowl", 360.0, "refunded", now - timedelta(days=1), "Wrong item", False),
            ("ORD-105", "Kabir Mehta", "+91-9822334455", "Sushi Platter", 920.0, "in_transit", now, "Delayed 20 mins", False),
        ]
        for o in orders:
            await conn.execute(
                """
                INSERT INTO orders (order_id, customer_name, customer_phone, item_summary, amount_inr, status, delivered_at, issue_reported, eligible_for_refund)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                ON CONFLICT (order_id) DO NOTHING
                """,
                *o,
            )

    def _row_to_team(self, row: asyncpg.Record) -> dict[str, Any]:
        d = dict(row)
        d["id"] = str(d["id"])
        for jf in ("blocked_topics", "ab_config"):
            if isinstance(d.get(jf), str):
                d[jf] = json.loads(d[jf])
        d["created_at"] = _iso(d.get("created_at"))
        return d

    async def create_team_with_key(
        self,
        name: str,
        routing_policy: str = "fastest",
        rpm_limit: int = 60,
        budget_inr: float = 500.0,
        token_budget: int = 2_000_000,
        blocked_topics: list[str] | None = None,
        cache_enabled: bool = True,
        cache_threshold: float = 0.92,
        cache_ttl_seconds: int = 3600,
    ) -> dict[str, Any]:
        assert self.pool is not None
        team_id = uuid.uuid4()
        key_id = uuid.uuid4()
        raw_key = generate_api_key()
        topics = blocked_topics or []
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO teams (id, name, routing_policy, rpm_limit, budget_inr, token_budget, blocked_topics, cache_enabled, cache_threshold, cache_ttl_seconds)
                VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9,$10)
                RETURNING *
                """,
                team_id,
                name,
                routing_policy,
                rpm_limit,
                budget_inr,
                token_budget,
                json.dumps(topics),
                cache_enabled,
                cache_threshold,
                cache_ttl_seconds,
            )
            await conn.execute(
                """
                INSERT INTO api_keys (id, team_id, key_hash, key_prefix, raw_hint, label)
                VALUES ($1,$2,$3,$4,$5,'default')
                """,
                key_id,
                team_id,
                hash_api_key(raw_key),
                raw_key[:10],
                raw_key[-4:],
            )
        team = self._row_to_team(row)
        return {"team": team, "api_key": raw_key, "key_id": str(key_id)}

    async def get_team_by_api_key(self, raw_key: str) -> dict[str, Any] | None:
        assert self.pool is not None
        kh = hash_api_key(raw_key)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT t.*, k.id AS api_key_id, k.rpm_override, k.is_active AS key_active
                FROM api_keys k
                JOIN teams t ON t.id = k.team_id
                WHERE k.key_hash = $1
                """,
                kh,
            )
        if not row or not row["key_active"]:
            return None
        d = self._row_to_team(row)
        d["api_key_id"] = str(row["api_key_id"])
        d["effective_rpm"] = row["rpm_override"] or row["rpm_limit"]
        return d

    async def list_teams(self) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM teams ORDER BY created_at DESC")
            keys = await conn.fetch("SELECT id, team_id, key_prefix, raw_hint, label, rpm_override, is_active, created_at FROM api_keys ORDER BY created_at DESC")
        keys_by_team: dict[str, list[dict[str, Any]]] = {}
        for k in keys:
            kd = dict(k)
            tid = str(kd.pop("team_id"))
            kd["id"] = str(kd["id"])
            kd["created_at"] = _iso(kd["created_at"])
            keys_by_team.setdefault(tid, []).append(kd)
        result = []
        for r in rows:
            t = self._row_to_team(r)
            t["keys"] = keys_by_team.get(t["id"], [])
            result.append(t)
        return result

    async def update_team(self, team_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        assert self.pool is not None
        allowed = {
            "routing_policy", "rpm_limit", "budget_inr", "token_budget",
            "blocked_topics", "cache_enabled", "cache_threshold", "cache_ttl_seconds",
            "shadow_model", "shadow_sample_rate", "ab_config", "is_active",
        }
        sets = []
        vals: list[Any] = [uuid.UUID(team_id)]
        idx = 2
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k in ("blocked_topics", "ab_config"):
                sets.append(f"{k} = ${idx}::jsonb")
                vals.append(json.dumps(v) if v is not None else "null")
            else:
                sets.append(f"{k} = ${idx}")
                vals.append(v)
            idx += 1
        if not sets:
            return None
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                f"UPDATE teams SET {', '.join(sets)} WHERE id = $1 RETURNING *",
                *vals,
            )
        return self._row_to_team(row) if row else None

    async def create_api_key(self, team_id: str, label: str = "key", rpm_override: int | None = None) -> dict[str, Any]:
        assert self.pool is not None
        raw_key = generate_api_key()
        key_id = uuid.uuid4()
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO api_keys (id, team_id, key_hash, key_prefix, raw_hint, label, rpm_override)
                VALUES ($1,$2,$3,$4,$5,$6,$7)
                """,
                key_id,
                uuid.UUID(team_id),
                hash_api_key(raw_key),
                raw_key[:10],
                raw_key[-4:],
                label,
                rpm_override,
            )
        return {"id": str(key_id), "api_key": raw_key, "label": label, "key_prefix": raw_key[:10]}

    async def delete_team(self, team_id: str) -> bool:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            res = await conn.execute("DELETE FROM teams WHERE id = $1", uuid.UUID(team_id))
        return res.endswith("1")

    async def set_api_key_active(self, key_id: str, is_active: bool) -> dict[str, Any] | None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE api_keys SET is_active = $2 WHERE id = $1 RETURNING id, team_id, key_prefix, raw_hint, label, is_active",
                uuid.UUID(key_id),
                is_active,
            )
        if not row:
            return None
        d = dict(row)
        d["id"] = str(d["id"])
        d["team_id"] = str(d["team_id"])
        return d

    async def delete_api_key(self, key_id: str) -> bool:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            res = await conn.execute("DELETE FROM api_keys WHERE id = $1", uuid.UUID(key_id))
        return res.endswith("1")

    async def record_usage(self, team_id: str, tokens: int, cost_inr: float) -> None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE teams
                SET tokens_used = tokens_used + $2,
                    spent_inr = spent_inr + $3
                WHERE id = $1
                """,
                uuid.UUID(team_id),
                tokens,
                cost_inr,
            )

    async def list_prompts(self) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            prompts = await conn.fetch("SELECT * FROM prompts ORDER BY slug")
            versions = await conn.fetch("SELECT * FROM prompt_versions ORDER BY slug, version")
        vmap: dict[str, list[dict[str, Any]]] = {}
        for v in versions:
            vd = dict(v)
            vd["id"] = str(vd["id"])
            if isinstance(vd["variables"], str):
                vd["variables"] = json.loads(vd["variables"])
            vd["created_at"] = _iso(vd["created_at"])
            vmap.setdefault(vd["slug"], []).append(vd)
        out = []
        for p in prompts:
            pd = dict(p)
            pd["updated_at"] = _iso(pd["updated_at"])
            pd["versions"] = vmap.get(pd["slug"], [])
            out.append(pd)
        return out

    async def get_prompt(self, slug: str, version: int | None = None) -> dict[str, Any] | None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            p = await conn.fetchrow("SELECT * FROM prompts WHERE slug = $1", slug)
            if not p:
                return None
            target_v = version or p["active_version"]
            pv = await conn.fetchrow(
                "SELECT * FROM prompt_versions WHERE slug = $1 AND version = $2",
                slug,
                target_v,
            )
        if not pv:
            return None
        d = dict(pv)
        d["id"] = str(d["id"])
        d["active_version"] = p["active_version"]
        if isinstance(d["variables"], str):
            d["variables"] = json.loads(d["variables"])
        d["created_at"] = _iso(d["created_at"])
        return d

    async def create_prompt_version(
        self, slug: str, template: str, description: str = "", variables: list[str] | None = None
    ) -> dict[str, Any]:
        assert self.pool is not None
        vars_list = variables or []
        async with self.pool.acquire() as conn:
            existing = await conn.fetchrow("SELECT * FROM prompts WHERE slug = $1", slug)
            if not existing:
                await conn.execute(
                    "INSERT INTO prompts (slug, description, active_version) VALUES ($1, $2, 1)",
                    slug,
                    description,
                )
                next_ver = 1
            else:
                max_v = await conn.fetchval(
                    "SELECT COALESCE(MAX(version), 0) FROM prompt_versions WHERE slug = $1", slug
                )
                next_ver = int(max_v) + 1
            row = await conn.fetchrow(
                """
                INSERT INTO prompt_versions (id, slug, version, template, variables)
                VALUES ($1,$2,$3,$4,$5::jsonb)
                RETURNING *
                """,
                uuid.uuid4(),
                slug,
                next_ver,
                template,
                json.dumps(vars_list),
            )
        d = dict(row)
        d["id"] = str(d["id"])
        d["created_at"] = _iso(d["created_at"])
        if isinstance(d["variables"], str):
            d["variables"] = json.loads(d["variables"])
        return d

    async def promote_prompt(self, slug: str, version: int) -> dict[str, Any] | None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            exists = await conn.fetchval(
                "SELECT 1 FROM prompt_versions WHERE slug = $1 AND version = $2", slug, version
            )
            if not exists:
                return None
            row = await conn.fetchrow(
                """
                UPDATE prompts SET active_version = $2, updated_at = NOW()
                WHERE slug = $1 RETURNING *
                """,
                slug,
                version,
            )
        d = dict(row)
        d["updated_at"] = _iso(d["updated_at"])
        return d

    async def list_eval_datasets(self) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM eval_datasets ORDER BY created_at DESC")
        out = []
        for r in rows:
            d = dict(r)
            d["id"] = str(d["id"])
            if isinstance(d["cases"], str):
                d["cases"] = json.loads(d["cases"])
            d["created_at"] = _iso(d["created_at"])
            out.append(d)
        return out

    async def create_eval_dataset(self, name: str, description: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO eval_datasets (id, name, description, cases)
                VALUES ($1,$2,$3,$4::jsonb)
                RETURNING *
                """,
                uuid.uuid4(),
                name,
                description,
                json.dumps(cases),
            )
        d = dict(row)
        d["id"] = str(d["id"])
        if isinstance(d["cases"], str):
            d["cases"] = json.loads(d["cases"])
        d["created_at"] = _iso(d["created_at"])
        return d

    async def create_eval_run(
        self, dataset_id: str, prompt_slug: str, versions: list[int], models: list[str]
    ) -> dict[str, Any]:
        assert self.pool is not None
        run_id = uuid.uuid4()
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO eval_runs (id, dataset_id, prompt_slug, versions, models, status)
                VALUES ($1,$2,$3,$4::jsonb,$5::jsonb,'queued')
                RETURNING *
                """,
                run_id,
                uuid.UUID(dataset_id),
                prompt_slug,
                json.dumps(versions),
                json.dumps(models),
            )
        return self._row_to_eval_run(row)

    def _row_to_eval_run(self, row: asyncpg.Record) -> dict[str, Any]:
        d = dict(row)
        d["id"] = str(d["id"])
        d["dataset_id"] = str(d["dataset_id"])
        for jf in ("versions", "models", "summary", "results"):
            if isinstance(d.get(jf), str):
                d[jf] = json.loads(d[jf])
        d["created_at"] = _iso(d.get("created_at"))
        d["completed_at"] = _iso(d.get("completed_at"))
        return d

    async def get_eval_run(self, run_id: str) -> dict[str, Any] | None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM eval_runs WHERE id = $1", uuid.UUID(run_id))
        return self._row_to_eval_run(row) if row else None

    async def update_eval_run(
        self, run_id: str, status: str, summary: dict[str, Any] | None = None, results: list[dict[str, Any]] | None = None
    ) -> None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE eval_runs
                SET status = $2,
                    summary = COALESCE($3::jsonb, summary),
                    results = COALESCE($4::jsonb, results),
                    completed_at = CASE WHEN $2 IN ('completed', 'failed') THEN NOW() ELSE completed_at END
                WHERE id = $1
                """,
                uuid.UUID(run_id),
                status,
                json.dumps(summary) if summary is not None else None,
                json.dumps(results) if results is not None else None,
            )

    async def list_eval_runs(self) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM eval_runs ORDER BY created_at DESC LIMIT 50")
        return [self._row_to_eval_run(r) for r in rows]

    async def search_semantic_cache(
        self,
        team_id: str,
        partition_key: str,
        entities_key: str,
        embedding: list[float],
        threshold: float,
    ) -> dict[str, Any] | None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT id, response_json, model, provider,
                       1 - (embedding <=> $4::vector) AS similarity
                FROM semantic_cache
                WHERE team_id = $1
                  AND partition_key = $2
                  AND entities_key = $3
                  AND expires_at > NOW()
                ORDER BY embedding <=> $4::vector ASC
                LIMIT 1
                """,
                uuid.UUID(team_id),
                partition_key,
                entities_key,
                embedding,
            )
            if not row or float(row["similarity"]) < threshold:
                return None
            await conn.execute("UPDATE semantic_cache SET hits = hits + 1 WHERE id = $1", row["id"])
        resp = row["response_json"]
        if isinstance(resp, str):
            resp = json.loads(resp)
        return {
            "response": resp,
            "model": row["model"],
            "provider": row["provider"],
            "similarity": round(float(row["similarity"]), 4),
        }

    async def save_semantic_cache(
        self,
        team_id: str,
        partition_key: str,
        prompt_text: str,
        entities_key: str,
        embedding: list[float],
        response_json: dict[str, Any],
        model: str,
        provider: str,
        ttl_seconds: int,
    ) -> None:
        assert self.pool is not None
        exp = _now() + timedelta(seconds=max(1, ttl_seconds))
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO semantic_cache (id, team_id, partition_key, prompt_text, entities_key, embedding, response_json, model, provider, expires_at)
                VALUES ($1,$2,$3,$4,$5,$6::vector,$7::jsonb,$8,$9,$10)
                """,
                uuid.uuid4(),
                uuid.UUID(team_id),
                partition_key,
                prompt_text[:2000],
                entities_key,
                embedding,
                json.dumps(response_json),
                model,
                provider,
                exp,
            )

    async def insert_trace(self, t: dict[str, Any]) -> None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO traces (
                    id, team_id, team_name, api_key_id, route, requested_model, provider, model, ab_variant,
                    prompt_tokens, completion_tokens, total_tokens, cost_inr, latency_ms, gateway_overhead_ms,
                    cache_hit, fallback_used, chaos_triggered, pii_redacted_count, schema_repaired, blocked,
                    status_code, error_message, request_preview, response_preview
                ) VALUES (
                    $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,$24,$25
                )
                ON CONFLICT (id) DO NOTHING
                """,
                uuid.UUID(t["id"]),
                uuid.UUID(t["team_id"]) if t.get("team_id") else None,
                t.get("team_name"),
                uuid.UUID(t["api_key_id"]) if t.get("api_key_id") else None,
                t.get("route", "fastest"),
                t.get("requested_model", "auto"),
                t.get("provider", "none"),
                t.get("model", "none"),
                t.get("ab_variant"),
                int(t.get("prompt_tokens", 0)),
                int(t.get("completion_tokens", 0)),
                int(t.get("total_tokens", 0)),
                float(t.get("cost_inr", 0.0)),
                float(t.get("latency_ms", 0.0)),
                float(t.get("gateway_overhead_ms", 0.0)),
                bool(t.get("cache_hit", False)),
                bool(t.get("fallback_used", False)),
                bool(t.get("chaos_triggered", False)),
                int(t.get("pii_redacted_count", 0)),
                bool(t.get("schema_repaired", False)),
                bool(t.get("blocked", False)),
                int(t.get("status_code", 200)),
                t.get("error_message"),
                t.get("request_preview"),
                t.get("response_preview"),
            )

    async def list_traces(self, limit: int = 50, team_id: str | None = None) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            if team_id:
                rows = await conn.fetch(
                    "SELECT * FROM traces WHERE team_id = $1 ORDER BY created_at DESC LIMIT $2",
                    uuid.UUID(team_id),
                    limit,
                )
            else:
                rows = await conn.fetch("SELECT * FROM traces ORDER BY created_at DESC LIMIT $1", limit)
        out = []
        for r in rows:
            d = dict(r)
            d["id"] = str(d["id"])
            d["team_id"] = str(d["team_id"]) if d["team_id"] else None
            d["api_key_id"] = str(d["api_key_id"]) if d["api_key_id"] else None
            d["created_at"] = _iso(d["created_at"])
            out.append(d)
        return out

    async def get_observability_metrics(self) -> dict[str, Any]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            agg = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) AS total_requests,
                    COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0) AS error_count,
                    COALESCE(SUM(CASE WHEN cache_hit THEN 1 ELSE 0 END), 0) AS cache_hits,
                    COALESCE(SUM(CASE WHEN fallback_used THEN 1 ELSE 0 END), 0) AS fallbacks,
                    COALESCE(SUM(pii_redacted_count), 0) AS pii_redacted_total,
                    COALESCE(SUM(cost_inr), 0.0) AS total_cost_inr,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY latency_ms), 0.0) AS p50_latency_ms,
                    COALESCE(PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY latency_ms), 0.0) AS p95_latency_ms
                FROM traces
                """
            )
            by_team = await conn.fetch(
                """
                SELECT COALESCE(team_name, 'unknown') AS team_name,
                       COUNT(*) AS requests,
                       COALESCE(SUM(total_tokens), 0) AS tokens,
                       COALESCE(SUM(cost_inr), 0.0) AS spend_inr,
                       COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0) AS errors
                FROM traces
                GROUP BY team_name
                ORDER BY spend_inr DESC
                """
            )
            ab_rows = await conn.fetch(
                """
                SELECT ab_variant, provider, model,
                       COUNT(*) AS requests,
                       COALESCE(AVG(latency_ms), 0.0) AS avg_latency_ms,
                       COALESCE(SUM(cost_inr), 0.0) AS total_cost_inr,
                       COALESCE(SUM(CASE WHEN status_code >= 400 THEN 1 ELSE 0 END), 0) AS errors
                FROM traces
                WHERE ab_variant IS NOT NULL
                GROUP BY ab_variant, provider, model
                """
            )
        total = int(agg["total_requests"])
        return {
            "total_requests": total,
            "error_count": int(agg["error_count"]),
            "error_rate": round(int(agg["error_count"]) / total, 4) if total else 0.0,
            "cache_hits": int(agg["cache_hits"]),
            "cache_hit_rate": round(int(agg["cache_hits"]) / total, 4) if total else 0.0,
            "fallbacks": int(agg["fallbacks"]),
            "pii_redacted_total": int(agg["pii_redacted_total"]),
            "total_cost_inr": round(float(agg["total_cost_inr"]), 4),
            "total_tokens": int(agg["total_tokens"]),
            "p50_latency_ms": round(float(agg["p50_latency_ms"]), 2),
            "p95_latency_ms": round(float(agg["p95_latency_ms"]), 2),
            "spend_by_team": [dict(r) for r in by_team],
            "ab_metrics": [dict(r) for r in ab_rows],
        }

    async def insert_shadow_comparison(self, s: dict[str, Any]) -> None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO shadow_comparisons (
                    id, trace_id, team_id, primary_provider, primary_model, shadow_provider, shadow_model,
                    primary_latency_ms, shadow_latency_ms, primary_cost_inr, shadow_cost_inr,
                    primary_preview, shadow_preview
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
                """,
                uuid.uuid4(),
                uuid.UUID(s["trace_id"]) if s.get("trace_id") else None,
                uuid.UUID(s["team_id"]) if s.get("team_id") else None,
                s.get("primary_provider"),
                s.get("primary_model"),
                s.get("shadow_provider"),
                s.get("shadow_model"),
                s.get("primary_latency_ms"),
                s.get("shadow_latency_ms"),
                s.get("primary_cost_inr"),
                s.get("shadow_cost_inr"),
                s.get("primary_preview"),
                s.get("shadow_preview"),
            )

    async def list_shadow_comparisons(self, limit: int = 25) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM shadow_comparisons ORDER BY created_at DESC LIMIT $1", limit)
        out = []
        for r in rows:
            d = dict(r)
            d["id"] = str(d["id"])
            d["trace_id"] = str(d["trace_id"]) if d["trace_id"] else None
            d["team_id"] = str(d["team_id"]) if d["team_id"] else None
            d["created_at"] = _iso(d["created_at"])
            out.append(d)
        return out

    async def get_order(self, order_id: str) -> dict[str, Any] | None:
        assert self.pool is not None
        norm_id = normalize_order_id(order_id)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM orders WHERE order_id = $1", norm_id)
        if not row:
            return None
        d = dict(row)
        d["delivered_at"] = _iso(d["delivered_at"])
        return d

    async def list_orders(self) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM orders ORDER BY order_id")
        out = []
        for r in rows:
            d = dict(r)
            d["delivered_at"] = _iso(d["delivered_at"])
            out.append(d)
        return out

    async def update_order_status(self, order_id: str, status: str, eligible: bool) -> None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            await conn.execute(
                "UPDATE orders SET status = $2, eligible_for_refund = $3 WHERE order_id = $1",
                order_id.upper(),
                status,
                eligible,
            )

    async def create_refund_ticket(self, order_id: str, action: str, refund_amount_inr: float, reason: str) -> dict[str, Any]:
        assert self.pool is not None
        tid = uuid.uuid4()
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO refund_tickets (id, order_id, action, refund_amount_inr, reason)
                VALUES ($1,$2,$3,$4,$5) RETURNING *
                """,
                tid,
                order_id.upper(),
                action,
                refund_amount_inr,
                reason,
            )
        d = dict(row)
        d["id"] = str(d["id"])
        d["created_at"] = _iso(d["created_at"])
        return d

    async def list_refund_tickets(self) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            rows = await conn.fetch("SELECT * FROM refund_tickets ORDER BY created_at DESC LIMIT 50")
        out = []
        for r in rows:
            d = dict(r)
            d["id"] = str(d["id"])
            d["created_at"] = _iso(d["created_at"])
            out.append(d)
        return out


class MemoryStore(BaseStore):
    """In-memory store used purely for offline pytest unit/integration runs without Postgres."""

    def __init__(self) -> None:
        self.teams: dict[str, dict[str, Any]] = {}
        self.keys_by_hash: dict[str, dict[str, Any]] = {}
        self.keys_by_team: dict[str, list[dict[str, Any]]] = {}
        self.prompts: dict[str, dict[str, Any]] = {}
        self.prompt_versions: dict[tuple[str, int], dict[str, Any]] = {}
        self.eval_datasets: dict[str, dict[str, Any]] = {}
        self.eval_runs: dict[str, dict[str, Any]] = {}
        self.semantic_cache: list[dict[str, Any]] = []
        self.traces: list[dict[str, Any]] = []
        self.shadow_comparisons: list[dict[str, Any]] = []
        self.orders: dict[str, dict[str, Any]] = {}
        self.refund_tickets: list[dict[str, Any]] = []

    async def init(self) -> None:
        if not self.teams:
            await self._seed_fixed("platform-admin", "tmt_admin_demo_key_001")
            await self._seed_fixed("refund-agent", "tmt_refund_agent_key_001")
        if not self.prompts:
            self.prompts["refund_agent_system"] = {
                "slug": "refund_agent_system",
                "description": "System prompt for Tomato Refund-Resolution Agent",
                "active_version": 1,
                "updated_at": _iso(_now()),
            }
            self.prompt_versions[("refund_agent_system", 1)] = {
                "id": str(uuid.uuid4()),
                "slug": "refund_agent_system",
                "version": 1,
                "template": "You are Tomato's helpful refund assistant for {{brand}}. Help customers politely.",
                "variables": ["brand"],
                "created_at": _iso(_now()),
            }
            self.prompt_versions[("refund_agent_system", 2)] = {
                "id": str(uuid.uuid4()),
                "slug": "refund_agent_system",
                "version": 2,
                "template": "You are Tomato's senior refund specialist for {{brand}}. Always lookup_order, check_refund_eligibility, auto-refund <= 1000 INR, else escalate_to_human.",
                "variables": ["brand"],
                "created_at": _iso(_now()),
            }
            ds_id = str(uuid.uuid4())
            self.eval_datasets[ds_id] = {
                "id": ds_id,
                "name": "refund-eval-v1",
                "description": "Core refund evaluation dataset",
                "cases": [
                    {
                        "id": "case-1",
                        "input": "My biryani order ORD-101 arrived spilled. Can I get a refund?",
                        "variables": {"brand": "Tomato Food"},
                        "expected_keywords": ["ORD-101", "refund"],
                    },
                    {
                        "id": "case-2",
                        "input": "Order ORD-103 worth 1850 INR had missing items.",
                        "variables": {"brand": "Tomato Food"},
                        "expected_keywords": ["escalat", "ORD-103"],
                    },
                ],
                "created_at": _iso(_now()),
            }
        if not self.orders:
            now = _now()
            seed_orders = [
                ("ORD-101", "Aarav Sharma", "+91-9876543210", "Hyderabadi Chicken Biryani x2", 540.0, "delivered", now - timedelta(hours=2), "Spilled packaging", True),
                ("ORD-102", "Priya Nair", "+91-9811122233", "Masala Dosa Combo", 280.0, "delivered", now - timedelta(days=9), "Cold food", False),
                ("ORD-103", "Rohan Verma", "+91-9900112233", "Party Pizza & Sides Box", 1850.0, "delivered", now - timedelta(hours=1), "2 pizzas missing", True),
                ("ORD-104", "Sneha Iyer", "+91-9765432109", "Paneer Tikka Bowl", 360.0, "refunded", now - timedelta(days=1), "Wrong item", False),
                ("ORD-105", "Kabir Mehta", "+91-9822334455", "Sushi Platter", 920.0, "in_transit", now, "Delayed 20 mins", False),
            ]
            for oid, cname, phone, items, amt, st, dat, issue, elig in seed_orders:
                self.orders[oid] = {
                    "order_id": oid,
                    "customer_name": cname,
                    "customer_phone": phone,
                    "item_summary": items,
                    "amount_inr": amt,
                    "status": st,
                    "delivered_at": _iso(dat),
                    "issue_reported": issue,
                    "eligible_for_refund": elig,
                }

    async def _seed_fixed(self, name: str, raw_key: str) -> None:
        tid = str(uuid.uuid4())
        kid = str(uuid.uuid4())
        self.teams[tid] = {
            "id": tid,
            "name": name,
            "routing_policy": "fastest",
            "rpm_limit": 120,
            "budget_inr": 500.0,
            "spent_inr": 0.0,
            "token_budget": 2_000_000,
            "tokens_used": 0,
            "blocked_topics": [],
            "cache_enabled": True,
            "cache_threshold": 0.92,
            "cache_ttl_seconds": 3600,
            "shadow_model": None,
            "shadow_sample_rate": 0.0,
            "ab_config": None,
            "is_active": True,
            "created_at": _iso(_now()),
        }
        krec = {
            "id": kid,
            "team_id": tid,
            "key_prefix": raw_key[:10],
            "raw_hint": raw_key[-4:],
            "label": "default",
            "rpm_override": None,
            "is_active": True,
            "created_at": _iso(_now()),
        }
        self.keys_by_hash[hash_api_key(raw_key)] = krec
        self.keys_by_team[tid] = [krec]

    async def close(self) -> None:
        pass

    async def create_team_with_key(
        self,
        name: str,
        routing_policy: str = "fastest",
        rpm_limit: int = 60,
        budget_inr: float = 500.0,
        token_budget: int = 2_000_000,
        blocked_topics: list[str] | None = None,
        cache_enabled: bool = True,
        cache_threshold: float = 0.92,
        cache_ttl_seconds: int = 3600,
    ) -> dict[str, Any]:
        tid = str(uuid.uuid4())
        kid = str(uuid.uuid4())
        raw_key = generate_api_key()
        team = {
            "id": tid,
            "name": name,
            "routing_policy": routing_policy,
            "rpm_limit": rpm_limit,
            "budget_inr": budget_inr,
            "spent_inr": 0.0,
            "token_budget": token_budget,
            "tokens_used": 0,
            "blocked_topics": blocked_topics or [],
            "cache_enabled": cache_enabled,
            "cache_threshold": cache_threshold,
            "cache_ttl_seconds": cache_ttl_seconds,
            "shadow_model": None,
            "shadow_sample_rate": 0.0,
            "ab_config": None,
            "is_active": True,
            "created_at": _iso(_now()),
        }
        self.teams[tid] = team
        krec = {
            "id": kid,
            "team_id": tid,
            "key_prefix": raw_key[:10],
            "raw_hint": raw_key[-4:],
            "label": "default",
            "rpm_override": None,
            "is_active": True,
            "created_at": _iso(_now()),
        }
        self.keys_by_hash[hash_api_key(raw_key)] = krec
        self.keys_by_team[tid] = [krec]
        return {"team": dict(team), "api_key": raw_key, "key_id": kid}

    async def get_team_by_api_key(self, raw_key: str) -> dict[str, Any] | None:
        krec = self.keys_by_hash.get(hash_api_key(raw_key))
        if not krec or not krec["is_active"]:
            return None
        team = self.teams.get(krec["team_id"])
        if not team:
            return None
        out = dict(team)
        out["api_key_id"] = krec["id"]
        out["effective_rpm"] = krec["rpm_override"] or team["rpm_limit"]
        return out

    async def list_teams(self) -> list[dict[str, Any]]:
        out = []
        for tid, t in self.teams.items():
            td = dict(t)
            td["keys"] = list(self.keys_by_team.get(tid, []))
            out.append(td)
        return out

    async def update_team(self, team_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
        t = self.teams.get(team_id)
        if not t:
            return None
        for k, v in patch.items():
            if k in t:
                t[k] = v
        return dict(t)

    async def create_api_key(self, team_id: str, label: str = "key", rpm_override: int | None = None) -> dict[str, Any]:
        raw_key = generate_api_key()
        kid = str(uuid.uuid4())
        krec = {
            "id": kid,
            "team_id": team_id,
            "key_prefix": raw_key[:10],
            "raw_hint": raw_key[-4:],
            "label": label,
            "rpm_override": rpm_override,
            "is_active": True,
            "created_at": _iso(_now()),
        }
        self.keys_by_hash[hash_api_key(raw_key)] = krec
        self.keys_by_team.setdefault(team_id, []).append(krec)
        return {"id": kid, "api_key": raw_key, "label": label, "key_prefix": raw_key[:10]}

    async def delete_team(self, team_id: str) -> bool:
        if team_id not in self.teams:
            return False
        self.teams.pop(team_id, None)
        self.keys_by_team.pop(team_id, None)
        for kh in [h for h, k in self.keys_by_hash.items() if k["team_id"] == team_id]:
            self.keys_by_hash.pop(kh, None)
        self.semantic_cache = [c for c in self.semantic_cache if c["team_id"] != team_id]
        return True

    async def set_api_key_active(self, key_id: str, is_active: bool) -> dict[str, Any] | None:
        for k in self.keys_by_hash.values():
            if k["id"] == key_id:
                k["is_active"] = is_active
                return dict(k)
        return None

    async def delete_api_key(self, key_id: str) -> bool:
        for kh, k in list(self.keys_by_hash.items()):
            if k["id"] == key_id:
                self.keys_by_hash.pop(kh, None)
                tid = k["team_id"]
                if tid in self.keys_by_team:
                    self.keys_by_team[tid] = [x for x in self.keys_by_team[tid] if x["id"] != key_id]
                return True
        return False

    async def record_usage(self, team_id: str, tokens: int, cost_inr: float) -> None:
        t = self.teams.get(team_id)
        if t:
            t["tokens_used"] += tokens
            t["spent_inr"] = round(t["spent_inr"] + cost_inr, 6)

    async def list_prompts(self) -> list[dict[str, Any]]:
        out = []
        for slug, p in self.prompts.items():
            pd = dict(p)
            pd["versions"] = [
                dict(v) for (s, _), v in sorted(self.prompt_versions.items(), key=lambda x: x[0][1]) if s == slug
            ]
            out.append(pd)
        return out

    async def get_prompt(self, slug: str, version: int | None = None) -> dict[str, Any] | None:
        p = self.prompts.get(slug)
        if not p:
            return None
        v = version or p["active_version"]
        pv = self.prompt_versions.get((slug, v))
        if not pv:
            return None
        return {**pv, "active_version": p["active_version"]}

    async def create_prompt_version(
        self, slug: str, template: str, description: str = "", variables: list[str] | None = None
    ) -> dict[str, Any]:
        if slug not in self.prompts:
            self.prompts[slug] = {
                "slug": slug,
                "description": description,
                "active_version": 1,
                "updated_at": _iso(_now()),
            }
            next_v = 1
        else:
            existing = [v for (s, v) in self.prompt_versions if s == slug]
            next_v = max(existing, default=0) + 1
        rec = {
            "id": str(uuid.uuid4()),
            "slug": slug,
            "version": next_v,
            "template": template,
            "variables": variables or [],
            "created_at": _iso(_now()),
        }
        self.prompt_versions[(slug, next_v)] = rec
        return dict(rec)

    async def promote_prompt(self, slug: str, version: int) -> dict[str, Any] | None:
        if (slug, version) not in self.prompt_versions or slug not in self.prompts:
            return None
        self.prompts[slug]["active_version"] = version
        self.prompts[slug]["updated_at"] = _iso(_now())
        return dict(self.prompts[slug])

    async def list_eval_datasets(self) -> list[dict[str, Any]]:
        return list(self.eval_datasets.values())

    async def create_eval_dataset(self, name: str, description: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
        did = str(uuid.uuid4())
        rec = {"id": did, "name": name, "description": description, "cases": cases, "created_at": _iso(_now())}
        self.eval_datasets[did] = rec
        return rec

    async def create_eval_run(
        self, dataset_id: str, prompt_slug: str, versions: list[int], models: list[str]
    ) -> dict[str, Any]:
        rid = str(uuid.uuid4())
        rec = {
            "id": rid,
            "dataset_id": dataset_id,
            "prompt_slug": prompt_slug,
            "versions": versions,
            "models": models,
            "status": "queued",
            "summary": None,
            "results": None,
            "created_at": _iso(_now()),
            "completed_at": None,
        }
        self.eval_runs[rid] = rec
        return dict(rec)

    async def get_eval_run(self, run_id: str) -> dict[str, Any] | None:
        r = self.eval_runs.get(run_id)
        return dict(r) if r else None

    async def update_eval_run(
        self, run_id: str, status: str, summary: dict[str, Any] | None = None, results: list[dict[str, Any]] | None = None
    ) -> None:
        r = self.eval_runs.get(run_id)
        if not r:
            return
        r["status"] = status
        if summary is not None:
            r["summary"] = summary
        if results is not None:
            r["results"] = results
        if status in ("completed", "failed"):
            r["completed_at"] = _iso(_now())

    async def list_eval_runs(self) -> list[dict[str, Any]]:
        return sorted(self.eval_runs.values(), key=lambda x: x["created_at"], reverse=True)

    async def search_semantic_cache(
        self,
        team_id: str,
        partition_key: str,
        entities_key: str,
        embedding: list[float],
        threshold: float,
    ) -> dict[str, Any] | None:
        now = _now()
        best: tuple[float, dict[str, Any]] | None = None
        for entry in self.semantic_cache:
            if (
                entry["team_id"] == team_id
                and entry["partition_key"] == partition_key
                and entry["entities_key"] == entities_key
                and entry["expires_at"] > now
            ):
                sim = _cosine_similarity(embedding, entry["embedding"])
                if sim >= threshold and (best is None or sim > best[0]):
                    best = (sim, entry)
        if not best:
            return None
        sim, entry = best
        entry["hits"] += 1
        return {
            "response": entry["response_json"],
            "model": entry["model"],
            "provider": entry["provider"],
            "similarity": round(sim, 4),
        }

    async def save_semantic_cache(
        self,
        team_id: str,
        partition_key: str,
        prompt_text: str,
        entities_key: str,
        embedding: list[float],
        response_json: dict[str, Any],
        model: str,
        provider: str,
        ttl_seconds: int,
    ) -> None:
        self.semantic_cache.append(
            {
                "id": str(uuid.uuid4()),
                "team_id": team_id,
                "partition_key": partition_key,
                "prompt_text": prompt_text,
                "entities_key": entities_key,
                "embedding": embedding,
                "response_json": response_json,
                "model": model,
                "provider": provider,
                "hits": 0,
                "expires_at": _now() + timedelta(seconds=max(1, ttl_seconds)),
            }
        )

    async def insert_trace(self, t: dict[str, Any]) -> None:
        if any(x["id"] == t["id"] for x in self.traces):
            return
        item = dict(t)
        item.setdefault("created_at", _iso(_now()))
        self.traces.insert(0, item)

    async def list_traces(self, limit: int = 50, team_id: str | None = None) -> list[dict[str, Any]]:
        items = [t for t in self.traces if not team_id or t.get("team_id") == team_id]
        return items[:limit]

    async def get_observability_metrics(self) -> dict[str, Any]:
        total = len(self.traces)
        errs = sum(1 for t in self.traces if int(t.get("status_code", 200)) >= 400)
        hits = sum(1 for t in self.traces if t.get("cache_hit"))
        fallbacks = sum(1 for t in self.traces if t.get("fallback_used"))
        pii = sum(int(t.get("pii_redacted_count", 0)) for t in self.traces)
        cost = sum(float(t.get("cost_inr", 0.0)) for t in self.traces)
        toks = sum(int(t.get("total_tokens", 0)) for t in self.traces)
        lats = sorted(float(t.get("latency_ms", 0.0)) for t in self.traces)

        def pct(p: float) -> float:
            if not lats:
                return 0.0
            idx = min(len(lats) - 1, max(0, int(math.ceil(p * len(lats))) - 1))
            return round(lats[idx], 2)

        by_team: dict[str, dict[str, Any]] = {}
        for t in self.traces:
            tn = t.get("team_name") or "unknown"
            b = by_team.setdefault(tn, {"team_name": tn, "requests": 0, "tokens": 0, "spend_inr": 0.0, "errors": 0})
            b["requests"] += 1
            b["tokens"] += int(t.get("total_tokens", 0))
            b["spend_inr"] = round(b["spend_inr"] + float(t.get("cost_inr", 0.0)), 6)
            if int(t.get("status_code", 200)) >= 400:
                b["errors"] += 1

        return {
            "total_requests": total,
            "error_count": errs,
            "error_rate": round(errs / total, 4) if total else 0.0,
            "cache_hits": hits,
            "cache_hit_rate": round(hits / total, 4) if total else 0.0,
            "fallbacks": fallbacks,
            "pii_redacted_total": pii,
            "total_cost_inr": round(cost, 4),
            "total_tokens": toks,
            "p50_latency_ms": pct(0.50),
            "p95_latency_ms": pct(0.95),
            "spend_by_team": list(by_team.values()),
            "ab_metrics": [],
        }

    async def insert_shadow_comparison(self, s: dict[str, Any]) -> None:
        self.shadow_comparisons.insert(0, {**s, "id": str(uuid.uuid4()), "created_at": _iso(_now())})

    async def list_shadow_comparisons(self, limit: int = 25) -> list[dict[str, Any]]:
        return self.shadow_comparisons[:limit]

    async def get_order(self, order_id: str) -> dict[str, Any] | None:
        o = self.orders.get(normalize_order_id(order_id))
        return dict(o) if o else None

    async def list_orders(self) -> list[dict[str, Any]]:
        return list(self.orders.values())

    async def update_order_status(self, order_id: str, status: str, eligible: bool) -> None:
        o = self.orders.get(order_id.upper())
        if o:
            o["status"] = status
            o["eligible_for_refund"] = eligible

    async def create_refund_ticket(self, order_id: str, action: str, refund_amount_inr: float, reason: str) -> dict[str, Any]:
        rec = {
            "id": str(uuid.uuid4()),
            "order_id": order_id.upper(),
            "action": action,
            "refund_amount_inr": refund_amount_inr,
            "reason": reason,
            "created_at": _iso(_now()),
        }
        self.refund_tickets.insert(0, rec)
        return rec

    async def list_refund_tickets(self) -> list[dict[str, Any]]:
        return list(self.refund_tickets)
