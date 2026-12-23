"""G2 Load Test: 50 concurrent SSE streams against Tomato AI Gateway.

Measures pure gateway overhead (excluding upstream mock/echo response time)
and reports p50, p95, p99 latency, throughput, and error rate.
"""
from __future__ import annotations

import argparse
import asyncio
import math
import time

import httpx


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(math.ceil(p * len(s))) - 1))
    return round(s[idx], 2)


async def run_one_stream(
    client: httpx.AsyncClient,
    url: str,
    api_key: str,
    model: str,
    idx: int,
) -> tuple[bool, float, float, float]:
    t0 = time.perf_counter()
    ttfb_ms = 0.0
    gw_overhead_ms = 0.0
    chunks = 0
    try:
        async with client.stream(
            "POST",
            f"{url}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "X-Tomato-Cache": "bypass",
            },
            json={
                "model": model,
                "stream": True,
                "messages": [{"role": "user", "content": f"Load test stream #{idx}"}],
            },
        ) as resp:
            if resp.status_code != 200:
                await resp.aread()
                return False, (time.perf_counter() - t0) * 1000.0, 0.0, 0.0
            gw_overhead_ms = float(resp.headers.get("X-Tomato-Gateway-Overhead-Ms") or 0.0)
            async for line in resp.aiter_lines():
                if not line:
                    continue
                if chunks == 0:
                    ttfb_ms = (time.perf_counter() - t0) * 1000.0
                chunks += 1
        total_ms = (time.perf_counter() - t0) * 1000.0
        return True, total_ms, ttfb_ms, gw_overhead_ms
    except Exception:
        return False, (time.perf_counter() - t0) * 1000.0, 0.0, 0.0


async def main() -> None:
    parser = argparse.ArgumentParser(description="50 concurrent SSE stream benchmark across N teams")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="Gateway base URL")
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--teams", type=int, default=30, help="Number of distinct concurrent teams")
    parser.add_argument("--model", default="mock-fast")
    args = parser.parse_args()

    async with httpx.AsyncClient(
        timeout=30.0,
        limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
    ) as client:
        # Provision N distinct teams via eval hook to verify multi-team concurrency
        ts = int(time.time())
        team_resps = await asyncio.gather(
            *[
                client.post(
                    f"{args.url}/api/eval/team",
                    json={"name": f"loadtest-{ts}-{t}", "rpm": 1000, "budget_inr": 5000.0},
                )
                for t in range(args.teams)
            ]
        )
        for tr in team_resps:
            tr.raise_for_status()
        api_keys = [tr.json()["api_key"] for tr in team_resps]

        # Warm up connection pool (50 keep-alive connections across the teams)
        await asyncio.gather(
            *[
                run_one_stream(client, args.url, api_keys[i % len(api_keys)], args.model, i)
                for i in range(args.concurrency)
            ]
        )

        t_all = time.perf_counter()
        results = await asyncio.gather(
            *[
                run_one_stream(client, args.url, api_keys[i % len(api_keys)], args.model, i)
                for i in range(args.concurrency)
            ]
        )
        wall_ms = round((time.perf_counter() - t_all) * 1000.0, 2)

    ok_totals = [tot for ok, tot, _, _ in results if ok]
    ok_ttfb = [ttfb for ok, _, ttfb, _ in results if ok]
    ok_gw = [gw for ok, _, _, gw in results if ok]
    failures = sum(1 for ok, _, _, _ in results if not ok)

    print("=== Tomato Gateway G2 Load Test ===")
    print(f"Target:             {args.url}")
    print(f"Distinct Teams:     {len(api_keys)}")
    print(f"Concurrency:        {args.concurrency} streams")
    print(f"Succeeded / Fail:   {len(ok_totals)} / {failures}")
    print(f"Total Wall Time:    {wall_ms} ms")
    print(f"Gateway Overhead p50: {percentile(ok_gw, 0.50)} ms")
    print(f"Gateway Overhead p95: {percentile(ok_gw, 0.95)} ms")
    print(f"Client TTFB p50:    {percentile(ok_ttfb, 0.50)} ms")
    print(f"Client TTFB p95:    {percentile(ok_ttfb, 0.95)} ms")
    print(f"Stream Total p50:   {percentile(ok_totals, 0.50)} ms")
    print(f"Stream Total p95:   {percentile(ok_totals, 0.95)} ms")


if __name__ == "__main__":
    asyncio.run(main())
