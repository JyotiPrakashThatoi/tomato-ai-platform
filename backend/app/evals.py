from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from typing import Any

from app.agent import REFUND_AGENT_TOOLS, execute_refund_tool
from app.config import Settings, compute_cost_inr
from app.guardrails import validate_json_schema
from app.prompts import render_prompt_template
from app.providers import ProviderError
from app.router import GatewayRouter, RouteCandidate, build_candidate_chain


class _EvalOrderSandbox:
    """Read-only proxy over store orders so eval runs execute tools without mutating live DB state."""

    def __init__(self, store: Any) -> None:
        self._store = store
        self._overrides: dict[str, dict[str, Any]] = {}

    async def get_order(self, order_id: str) -> dict[str, Any] | None:
        oid = order_id.upper()
        if oid in self._overrides:
            return dict(self._overrides[oid])
        return await self._store.get_order(oid)

    async def update_order_status(self, order_id: str, status: str, eligible: bool) -> None:
        cur = await self.get_order(order_id)
        if cur:
            cur["status"] = status
            cur["eligible_for_refund"] = eligible
            self._overrides[order_id.upper()] = cur

    async def create_refund_ticket(self, order_id: str, action: str, refund_amount_inr: float, reason: str) -> dict[str, Any]:
        return {
            "id": str(uuid.uuid4()),
            "order_id": order_id.upper(),
            "action": action,
            "refund_amount_inr": refund_amount_inr,
            "reason": reason,
        }


async def execute_eval_run(
    run_id: str,
    store: Any,
    router: GatewayRouter,
    settings: Settings,
) -> None:
    """Run prompt versions x models across an eval dataset and record accuracy, latency, and cost."""
    run = await store.get_eval_run(run_id)
    if not run:
        return

    await store.update_eval_run(run_id, status="running")
    datasets = await store.list_eval_datasets()
    dataset = next((d for d in datasets if d["id"] == run["dataset_id"]), None)
    if not dataset:
        await store.update_eval_run(run_id, status="failed", summary={"error": "Dataset not found"})
        return

    cases = dataset.get("cases", [])
    prompt_slug = run["prompt_slug"]
    versions: list[int] = run["versions"]
    models: list[str] = run["models"]

    results: list[dict[str, Any]] = []
    buckets: dict[str, dict[str, Any]] = {}

    for ver in versions:
        pv = await store.get_prompt(prompt_slug, version=ver)
        if not pv:
            continue
        for model_name in models:
            bucket_key = f"v{ver}::{model_name}"
            b = buckets.setdefault(
                bucket_key,
                {
                    "prompt_version": ver,
                    "model": model_name,
                    "total_cases": 0,
                    "passed_cases": 0,
                    "accuracy": 0.0,
                    "avg_latency_ms": 0.0,
                    "total_cost_inr": 0.0,
                    "latencies": [],
                },
            )
            for case in cases:
                sys_prompt = render_prompt_template(pv["template"], case.get("variables"))
                messages = [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": case["input"]},
                ]
                body: dict[str, Any] = {"model": model_name, "messages": messages, "temperature": 0.0}
                use_refund_tools = prompt_slug == "refund_agent_system"
                if use_refund_tools:
                    body["tools"] = REFUND_AGENT_TOOLS
                    body["tool_choice"] = "auto"
                if case.get("json_schema"):
                    body["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": "eval_output", "schema": case["json_schema"]},
                    }

                # Pin evals to the exact requested provider/model so cross-provider fallback
                # never skews model comparison metrics or mixes tool-call signatures.
                if "/" in model_name:
                    p_name, m_name = model_name.split("/", 1)
                    candidates = [RouteCandidate(provider=p_name, model=m_name)]
                else:
                    candidates = build_candidate_chain(model_name, {"routing_policy": "fastest"}, settings)[:1]
                t0 = time.perf_counter()
                passed = False
                output_text = ""
                cost = 0.0
                err_msg = None
                sandbox = _EvalOrderSandbox(store)
                try:
                    for _ in range(4):
                        resp, chosen, _, _ = await router.execute_non_stream(candidates, body, set())
                        usage = resp.get("usage") or {}
                        cost += compute_cost_inr(
                            chosen.model,
                            int(usage.get("prompt_tokens", 0)),
                            int(usage.get("completion_tokens", 0)),
                        )
                        msg = resp.get("choices", [{}])[0].get("message", {})
                        tcalls = msg.get("tool_calls") or []
                        if not tcalls or not use_refund_tools:
                            output_text = msg.get("content") or ""
                            break
                        messages.append(
                            {"role": "assistant", "content": msg.get("content"), "tool_calls": tcalls}
                        )
                        for tc in tcalls:
                            fn = tc.get("function", {})
                            fname = fn.get("name", "")
                            raw_args = fn.get("arguments", "{}")
                            try:
                                pargs = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                            except json.JSONDecodeError:
                                pargs = {}
                            tout = await execute_refund_tool(sandbox, fname, pargs)
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": tc.get("id", f"call_{fname}"),
                                    "name": fname,
                                    "content": json.dumps(tout),
                                }
                            )
                    passed = _score_case(output_text, case)
                except ProviderError as exc:
                    err_msg = exc.message
                lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                cost = round(cost, 6)
                if type(store).__name__ != "MemoryStore":
                    await asyncio.sleep(0.5)

                b["total_cases"] += 1
                if passed:
                    b["passed_cases"] += 1
                b["latencies"].append(lat_ms)
                b["total_cost_inr"] = round(b["total_cost_inr"] + cost, 6)

                results.append(
                    {
                        "case_id": case.get("id"),
                        "prompt_version": ver,
                        "model": model_name,
                        "passed": passed,
                        "latency_ms": lat_ms,
                        "cost_inr": cost,
                        "output_preview": output_text[:240],
                        "error": err_msg,
                    }
                )

    summary_list: list[dict[str, Any]] = []
    for b in buckets.values():
        n = b["total_cases"]
        lats = b.pop("latencies")
        b["accuracy"] = round((b["passed_cases"] / n) if n else 0.0, 4)
        b["avg_latency_ms"] = round((sum(lats) / len(lats)) if lats else 0.0, 2)
        summary_list.append(b)

    await store.update_eval_run(
        run_id,
        status="completed",
        summary={"comparisons": summary_list},
        results=results,
    )


def _score_case(output_text: str, case: dict[str, Any]) -> bool:
    if case.get("json_schema"):
        ok, _, _ = validate_json_schema(
            output_text,
            {"type": "json_schema", "json_schema": {"schema": case["json_schema"]}},
        )
        if not ok:
            return False
    kws = case.get("expected_keywords") or []
    if not kws:
        return bool(output_text.strip())
    low = re.sub(r"[\u2010-\u2015\u2212]", "-", output_text).lower()
    return all(str(kw).lower() in low for kw in kws)
