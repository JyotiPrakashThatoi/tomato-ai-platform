from __future__ import annotations

import time
from typing import Any

from app.config import Settings, compute_cost_inr
from app.guardrails import validate_json_schema
from app.prompts import render_prompt_template
from app.providers import ProviderError
from app.router import GatewayRouter, build_candidate_chain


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
                if case.get("json_schema"):
                    body["response_format"] = {
                        "type": "json_schema",
                        "json_schema": {"name": "eval_output", "schema": case["json_schema"]},
                    }

                candidates = build_candidate_chain(model_name, {"routing_policy": "fastest"}, settings)
                t0 = time.perf_counter()
                passed = False
                output_text = ""
                cost = 0.0
                err_msg = None
                try:
                    resp, chosen, _, _ = await router.execute_non_stream(candidates, body, set())
                    output_text = (
                        resp.get("choices", [{}])[0].get("message", {}).get("content") or ""
                    )
                    usage = resp.get("usage") or {}
                    cost = compute_cost_inr(
                        chosen.model,
                        int(usage.get("prompt_tokens", 0)),
                        int(usage.get("completion_tokens", 0)),
                    )
                    passed = _score_case(output_text, case)
                except ProviderError as exc:
                    err_msg = exc.message
                lat_ms = round((time.perf_counter() - t0) * 1000.0, 2)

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
    low = output_text.lower()
    return all(str(kw).lower() in low for kw in kws)
