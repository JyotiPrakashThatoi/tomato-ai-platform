from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.config import PROVIDER_BASE_URLS, Settings


class ProviderError(Exception):
    def __init__(self, status_code: int, message: str, provider: str, retryable: bool = True) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.provider = provider
        self.retryable = retryable


class ProviderClient:
    """Async OpenAI-compatible HTTP client with connection pooling for Groq and Gemini."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=5.0,
                read=settings.provider_timeout_seconds,
                write=10.0,
                pool=5.0,
            ),
            limits=httpx.Limits(max_keepalive_connections=100, max_connections=200),
        )

    async def close(self) -> None:
        await self._client.aclose()

    def configured_providers(self) -> list[str]:
        providers: list[str] = []
        if self.settings.groq_api_key:
            providers.append("groq")
        if self.settings.gemini_api_key:
            providers.append("gemini")
        if not providers:
            # Always advertise groq & gemini in eval providers list so chaos targets match config
            providers = ["groq", "gemini"]
        return providers

    def _api_key_for(self, provider: str) -> str:
        if provider == "groq":
            return self.settings.groq_api_key
        if provider == "gemini":
            return self.settings.gemini_api_key
        return ""

    def _build_payload(self, provider: str, model: str, body: dict[str, Any], stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": body["messages"],
            "stream": stream,
        }
        for field in ("temperature", "max_tokens", "top_p", "tools", "tool_choice", "stop"):
            if body.get(field) is not None:
                payload[field] = body[field]
        if body.get("response_format") is not None:
            rf = body["response_format"]
            # Gemini OpenAI-compat supports json_object and json_schema; Groq supports json_object / json_schema on supported models
            payload["response_format"] = rf
        if stream:
            payload["stream_options"] = {"include_usage": True}
        return payload

    async def chat_completion(
        self, provider: str, model: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        if provider == "mock" and self.settings.enable_mock_provider:
            return self._mock_completion(model, body)

        api_key = self._api_key_for(provider)
        base_url = PROVIDER_BASE_URLS.get(provider)
        if not base_url or not api_key:
            raise ProviderError(503, f"Provider '{provider}' is not configured with an API key", provider, retryable=True)

        payload = self._build_payload(provider, model, body, stream=False)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = await self._client.post(f"{base_url}/chat/completions", json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderError(504, f"{provider} timeout: {exc}", provider, retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(502, f"{provider} network error: {exc}", provider, retryable=True) from exc

        if resp.status_code == 429 or resp.status_code >= 500:
            raise ProviderError(resp.status_code, f"{provider} error {resp.status_code}: {resp.text[:300]}", provider, retryable=True)
        if resp.status_code >= 400:
            raise ProviderError(resp.status_code, f"{provider} rejected request: {resp.text[:300]}", provider, retryable=False)

        data = resp.json()
        data.setdefault("model", model)
        return data

    async def chat_completion_stream(
        self, provider: str, model: str, body: dict[str, Any]
    ) -> AsyncIterator[bytes]:
        if provider == "mock" and self.settings.enable_mock_provider:
            async for chunk in self._mock_stream(model, body):
                yield chunk
            return

        api_key = self._api_key_for(provider)
        base_url = PROVIDER_BASE_URLS.get(provider)
        if not base_url or not api_key:
            raise ProviderError(503, f"Provider '{provider}' is not configured with an API key", provider, retryable=True)

        payload = self._build_payload(provider, model, body, stream=True)
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with self._client.stream(
                "POST", f"{base_url}/chat/completions", json=payload, headers=headers
            ) as resp:
                if resp.status_code == 429 or resp.status_code >= 500:
                    err_body = (await resp.aread()).decode("utf-8", errors="ignore")
                    raise ProviderError(resp.status_code, f"{provider} stream {resp.status_code}: {err_body[:300]}", provider, retryable=True)
                if resp.status_code >= 400:
                    err_body = (await resp.aread()).decode("utf-8", errors="ignore")
                    raise ProviderError(resp.status_code, f"{provider} stream rejected: {err_body[:300]}", provider, retryable=False)

                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    yield (line + "\n\n").encode("utf-8")
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderError(504, f"{provider} stream timeout: {exc}", provider, retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(502, f"{provider} stream network error: {exc}", provider, retryable=True) from exc

    def _mock_completion(self, model: str, body: dict[str, Any]) -> dict[str, Any]:
        last = ""
        for m in reversed(body.get("messages", [])):
            if isinstance(m.get("content"), str):
                last = m["content"]
                break
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": f"[mock] Echo: {last[:120]}"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 10, "total_tokens": 22},
        }

    async def _mock_stream(self, model: str, body: dict[str, Any]) -> AsyncIterator[bytes]:
        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created = int(time.time())
        for tok in ["[mock] ", "Streaming ", "response ", "ok."]:
            chunk = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": tok}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(chunk)}\n\n".encode("utf-8")
        end = {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
        }
        yield f"data: {json.dumps(end)}\n\n".encode("utf-8")
        yield b"data: [DONE]\n\n"
