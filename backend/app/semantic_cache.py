from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

import httpx

from app.config import Settings
from app.guardrails import extract_entities_fingerprint
from app.redis_client import RedisManager

_SYNONYM_MAP = {
    "spoiled": "damaged",
    "ruined": "damaged",
    "broken": "damaged",
    "spilled": "damaged",
    "cold": "damaged",
    "reimburse": "refund",
    "reimbursement": "refund",
    "moneyback": "refund",
    "return": "refund",
    "rules": "policy",
    "guidelines": "policy",
    "terms": "policy",
    "status": "track",
    "where": "track",
    "delayed": "late",
    "slow": "late",
}


_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "what", "which", "who", "whom",
    "tell", "me", "my", "your", "our", "for", "of", "to", "in", "on", "at", "by",
    "can", "i", "you", "we", "please", "do", "does", "did", "how", "about", "get",
}


def local_embed(text: str, dims: int = 384) -> list[float]:
    """Fast (<1ms) deterministic feature-hashed embedding with synonym normalization."""
    vec = [0.0] * dims
    cleaned = re.sub(r"[^a-z0-9\s]", " ", text.lower())
    raw_words = [_SYNONYM_MAP.get(w, w) for w in cleaned.split() if w]
    words = [w for w in raw_words if w not in _STOPWORDS] or raw_words

    features: list[tuple[str, float]] = []
    for w in words:
        features.append((f"w:{w}", 3.0))
        if len(w) >= 4:
            for i in range(len(w) - 2):
                features.append((f"c:{w[i:i+3]}", 0.2))
    for i in range(len(words) - 1):
        features.append((f"b:{words[i]}_{words[i+1]}", 1.0))

    for feat, weight in features:
        h = int(hashlib.blake2b(feat.encode("utf-8"), digest_size=8).hexdigest(), 16)
        idx = h % dims
        sign = 1.0 if ((h >> 16) & 1) == 0 else -1.0
        vec[idx] += sign * weight

    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [round(v / norm, 6) for v in vec]


class SemanticCacheService:
    def __init__(self, settings: Settings, redis: RedisManager) -> None:
        self.settings = settings
        self.redis = redis
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(connect=2.0, read=4.0, write=2.0, pool=2.0))

    async def close(self) -> None:
        await self._http.aclose()

    def is_eligible(self, body: dict[str, Any], team: dict[str, Any], bypass: bool) -> bool:
        if bypass or not team.get("cache_enabled", True):
            return False
        if body.get("tools"):
            return False
        msgs = body.get("messages", [])
        if any(m.get("role") == "tool" or m.get("tool_calls") for m in msgs):
            return False
        temp = body.get("temperature")
        if temp is not None and float(temp) > 0.3:
            return False
        return True

    def _build_keys(self, body: dict[str, Any], team: dict[str, Any]) -> tuple[str, str, str, str]:
        msgs = body.get("messages", [])
        sys_parts = [str(m.get("content", "")) for m in msgs if m.get("role") == "system"]
        user_parts = [str(m.get("content", "")) for m in msgs if m.get("role") != "system"]
        user_text = "\n".join(user_parts).strip()

        rf = json.dumps(body.get("response_format") or {}, sort_keys=True)
        model_scope = body.get("model", "auto")
        if model_scope == "auto":
            model_scope = f"policy:{team.get('routing_policy', 'fastest')}"
        partition_raw = f"{'|'.join(sys_parts)}||{rf}||{model_scope}"
        partition_key = hashlib.sha256(partition_raw.encode("utf-8")).hexdigest()[:32]
        entities_key = extract_entities_fingerprint(user_text)
        l1_raw = f"{team['id']}:{partition_key}:{entities_key}:{' '.join(user_text.lower().split())}"
        l1_key = f"l1cache:{hashlib.sha256(l1_raw.encode('utf-8')).hexdigest()}"
        return partition_key, entities_key, user_text, l1_key

    async def get_embedding(self, text: str) -> list[float]:
        t_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        rkey = f"emb:{self.settings.embedding_mode}:{t_hash}"
        cached = await self.redis.client.get(rkey)
        if cached:
            return json.loads(cached)

        vec: list[float] | None = None
        if self.settings.embedding_mode == "gemini" and self.settings.gemini_api_key:
            try:
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"gemini-embedding-001:embedContent?key={self.settings.gemini_api_key}"
                )
                resp = await self._http.post(
                    url,
                    json={
                        "model": "models/gemini-embedding-001",
                        "content": {"parts": [{"text": text[:2000]}]},
                        "outputDimensionality": 384,
                    },
                )
                if resp.status_code == 200:
                    values = resp.json().get("embedding", {}).get("values")
                    if isinstance(values, list) and len(values) == 384:
                        vec = [float(x) for x in values]
            except Exception:
                vec = None

        if vec is None:
            vec = local_embed(text, dims=384)

        await self.redis.client.set(rkey, json.dumps(vec), ex=86400)
        return vec

    async def lookup(
        self, store: Any, body: dict[str, Any], team: dict[str, Any], bypass: bool = False
    ) -> dict[str, Any] | None:
        if not self.is_eligible(body, team, bypass):
            return None

        partition_key, entities_key, user_text, l1_key = self._build_keys(body, team)
        if not user_text:
            return None

        # Tier 1: Redis exact normalized prompt cache (<1ms)
        l1 = await self.redis.l1_cache_get(l1_key)
        if l1:
            await self.redis.incr_cache_metric(team["id"], hit=True)
            return {**l1, "similarity": 1.0, "tier": "L1"}

        # Tier 2: Semantic vector similarity in pgvector/MemoryStore (strictly team-isolated)
        threshold = float(team.get("cache_threshold") or self.settings.default_cache_threshold)
        emb = await self.get_embedding(user_text)
        hit = await store.search_semantic_cache(
            team_id=team["id"],
            partition_key=partition_key,
            entities_key=entities_key,
            embedding=emb,
            threshold=threshold,
        )
        if hit:
            ttl = int(team.get("cache_ttl_seconds") or self.settings.default_cache_ttl_seconds)
            await self.redis.l1_cache_set(l1_key, hit, ttl)
            await self.redis.incr_cache_metric(team["id"], hit=True)
            return {**hit, "tier": "L2"}

        await self.redis.incr_cache_metric(team["id"], hit=False)
        return None

    async def store_response(
        self,
        store: Any,
        body: dict[str, Any],
        team: dict[str, Any],
        response_json: dict[str, Any],
        provider: str,
        model: str,
        bypass: bool = False,
    ) -> None:
        if not self.is_eligible(body, team, bypass):
            return
        # Never cache tool-call responses
        choices = response_json.get("choices") or []
        if choices and choices[0].get("message", {}).get("tool_calls"):
            return

        partition_key, entities_key, user_text, l1_key = self._build_keys(body, team)
        if not user_text:
            return

        ttl = int(team.get("cache_ttl_seconds") or self.settings.default_cache_ttl_seconds)
        emb = await self.get_embedding(user_text)
        await store.save_semantic_cache(
            team_id=team["id"],
            partition_key=partition_key,
            prompt_text=user_text,
            entities_key=entities_key,
            embedding=emb,
            response_json=response_json,
            model=model,
            provider=provider,
            ttl_seconds=ttl,
        )
        await self.redis.l1_cache_set(
            l1_key,
            {"response": response_json, "model": model, "provider": provider},
            ttl,
        )
