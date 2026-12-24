"""Standalone stdio MCP server forwarding JSON-RPC requests to the live Tomato AI Platform /mcp endpoint."""
from __future__ import annotations

import json
import os
import sys

import httpx


def main() -> None:
    base_url = os.environ.get("TOMATO_GATEWAY_URL", "http://localhost:8000").rstrip("/")
    endpoint = f"{base_url}/mcp"
    with httpx.Client(timeout=15.0) as client:
        for line in sys.stdin:
            raw = line.strip()
            if not raw:
                continue
            try:
                req = json.loads(raw)
                resp = client.post(endpoint, json=req)
                if resp.text.strip():
                    sys.stdout.write(resp.text + "\n")
                    sys.stdout.flush()
            except Exception as exc:
                err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": str(exc)}}
                sys.stdout.write(json.dumps(err) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
