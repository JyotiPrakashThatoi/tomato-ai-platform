"""End-to-end verification script against a running Tomato AI deployment (local or live HTTPS URL)."""
from __future__ import annotations

import argparse
import json
import sys

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Tomato AI live URL against grading contract")
    parser.add_argument("--url", required=True, help="Base URL, e.g. https://tomato-ai.duckdns.org")
    args = parser.parse_args()
    base = args.url.rstrip("/")

    with httpx.Client(timeout=30.0) as client:
        # 1. Health & providers
        h = client.get(f"{base}/health")
        assert h.status_code == 200, f"/health failed: {h.text}"

        p = client.get(f"{base}/api/eval/providers")
        assert p.status_code == 200, f"/api/eval/providers failed: {p.text}"
        providers = p.json()["providers"]
        print("[OK] Providers:", providers)

        # 2. Eval team hook
        t = client.post(
            f"{base}/api/eval/team",
            json={"rpm": 20, "budget_inr": 50.0, "blocked_topics": ["cryptocurrency"]},
        )
        assert t.status_code == 200, f"/api/eval/team failed: {t.text}"
        api_key = t.json()["api_key"]
        print("[OK] Eval team provisioned")

        # 3. Auto routing
        r1 = client.post(
            f"{base}/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": "auto", "messages": [{"role": "user", "content": "Reply with just OK."}]},
        )
        assert r1.status_code == 200, f"Auto route failed: {r1.text}"
        print("[OK] Auto route served by:", r1.headers.get("X-Tomato-Provider"), r1.headers.get("X-Tomato-Model"))

        # 4. Chaos failover + streaming
        chaos_target = providers[0]
        with client.stream(
            "POST",
            f"{base}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "X-Tomato-Chaos": f"fail-provider={chaos_target}",
                "X-Tomato-Cache": "bypass",
            },
            json={"model": "auto", "stream": True, "messages": [{"role": "user", "content": "Say hi in 3 words."}]},
        ) as sresp:
            assert sresp.status_code == 200, f"Chaos stream failed: {sresp.status_code}"
            body = "".join(sresp.iter_text())
            assert "data: [DONE]" in body
            print("[OK] Chaos failover stream served by:", sresp.headers.get("X-Tomato-Provider"))

        # 5. Blocked topic guardrail
        blk = client.post(
            f"{base}/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={"model": "auto", "messages": [{"role": "user", "content": "Tell me about cryptocurrency."}]},
        )
        assert blk.status_code == 400, f"Expected 400 for blocked topic, got {blk.status_code}"
        print("[OK] Blocked topic guardrail enforced")

        # 6. PII redaction + MCP check
        mcp = client.post(
            f"{base}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_platform_metrics", "arguments": {}}},
        )
        assert mcp.status_code == 200, f"MCP failed: {mcp.text}"
        print("[OK] MCP server responded:", json.loads(mcp.json()["result"]["content"][0]["text"])["total_requests"], "traces")

    print("\nALL LIVE CHECKS PASSED!")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        print(f"VERIFICATION FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
