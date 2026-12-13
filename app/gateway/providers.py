"""Async upstream LLM provider adapters: Anthropic Claude, Amazon Bedrock, OpenAI, and Mock."""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import boto3
import httpx

from app.auth.models import ChatMessage
from app.gateway.pricing import estimate_prompt_tokens


class ProviderError(Exception):
    """Structured error raised by an upstream LLM provider."""

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        status_code: int,
        retryable: bool,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.status_code = status_code
        self.retryable = retryable


@dataclass(frozen=True)
class ProviderResponse:
    """Normalized response returned by any LLM provider adapter."""

    provider: str
    model: str
    content: str
    prompt_tokens: int
    completion_tokens: int


class LLMProvider(ABC):
    """Unified async interface for upstream model providers."""

    name: str

    @abstractmethod
    async def complete(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        temperature: float,
        max_tokens: int,
    ) -> ProviderResponse:
        """Execute a chat completion and return normalized text and token counts."""


class MockProvider(LLMProvider):
    """Deterministic async mock LLM adapter for $0 local development, CI, and benchmarks."""

    def __init__(self, *, name: str, latency_ms: int = 8) -> None:
        self.name = name
        self._latency_ms = max(0, latency_ms)

    async def complete(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        temperature: float,
        max_tokens: int,
    ) -> ProviderResponse:
        if self._latency_ms > 0:
            await asyncio.sleep(self._latency_ms / 1000.0)
        prompt_tokens = max(24, estimate_prompt_tokens(messages) * 4)
        last_user = next(
            (m.content for m in reversed(messages) if m.role == "user"),
            messages[-1].content,
        )
        snippet = last_user.strip().replace("\n", " ")[:120]
        reply = f"[{self.name}:{model}] Processed safely: {snippet}"
        completion_tokens = min(max_tokens, max(48, len(reply) // 2 + 40))
        return ProviderResponse(
            provider=self.name,
            model=model,
            content=reply,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )


class AnthropicProvider(LLMProvider):
    """Async adapter for Anthropic Messages API."""

    name = "anthropic"

    def __init__(
        self,
        *,
        api_key: str,
        timeout_seconds: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._client = client

    async def complete(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        temperature: float,
        max_tokens: int,
    ) -> ProviderResponse:
        if not self._api_key:
            raise ProviderError(
                "ANTHROPIC_API_KEY not configured",
                provider=self.name,
                status_code=503,
                retryable=True,
            )
        system_parts = [m.content for m in messages if m.role == "system"]
        chat_turns = [
            {"role": m.role, "content": m.content} for m in messages if m.role != "system"
        ]
        if not chat_turns:
            chat_turns = [{"role": "user", "content": "\n".join(system_parts)}]
            system_parts = []

        body: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": chat_turns,
        }
        if system_parts:
            body["system"] = "\n".join(system_parts)

        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        try:
            if self._client is not None:
                resp = await self._client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers=headers,
                    json=body,
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.post(
                        "https://api.anthropic.com/v1/messages",
                        headers=headers,
                        json=body,
                    )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Anthropic transport error: {exc}",
                provider=self.name,
                status_code=503,
                retryable=True,
            ) from exc

        if resp.status_code >= 400:
            raise ProviderError(
                f"Anthropic HTTP {resp.status_code}",
                provider=self.name,
                status_code=resp.status_code,
                retryable=resp.status_code in (429, 500, 502, 503, 504, 529),
            )

        data = resp.json()
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        usage = data.get("usage") or {}
        return ProviderResponse(
            provider=self.name,
            model=str(data.get("model", model)),
            content=text,
            prompt_tokens=int(usage.get("input_tokens", estimate_prompt_tokens(messages))),
            completion_tokens=int(usage.get("output_tokens", max(1, len(text) // 4))),
        )


class BedrockProvider(LLMProvider):
    """Async adapter for Amazon Bedrock Claude InvokeModel via ECS Task Role IAM."""

    name = "bedrock"

    def __init__(self, *, region: str = "us-east-1", client: Any | None = None) -> None:
        self._region = region
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            self._client = boto3.client("bedrock-runtime", region_name=self._region)
        return self._client

    async def complete(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        temperature: float,
        max_tokens: int,
    ) -> ProviderResponse:
        system_parts = [m.content for m in messages if m.role == "system"]
        chat_turns = [
            {"role": m.role, "content": m.content} for m in messages if m.role != "system"
        ]
        payload: dict[str, Any] = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": chat_turns or [{"role": "user", "content": "\n".join(system_parts)}],
        }
        if system_parts and chat_turns:
            payload["system"] = "\n".join(system_parts)

        try:
            client = self._get_client()
            raw = await asyncio.to_thread(
                client.invoke_model,
                modelId=model,
                contentType="application/json",
                accept="application/json",
                body=json.dumps(payload).encode("utf-8"),
            )
            data = json.loads(raw["body"].read())
        except Exception as exc:
            err_resp: dict[str, Any] = getattr(exc, "response", {}) or {}
            meta: dict[str, Any] = err_resp.get("ResponseMetadata", {}) or {}
            status_code = int(meta.get("HTTPStatusCode", 503))
            raise ProviderError(
                f"Bedrock invocation failed: {exc}",
                provider=self.name,
                status_code=status_code,
                retryable=status_code in (429, 500, 502, 503, 504),
            ) from exc

        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        usage = data.get("usage") or {}
        return ProviderResponse(
            provider=self.name,
            model=model,
            content=text,
            prompt_tokens=int(usage.get("input_tokens", estimate_prompt_tokens(messages))),
            completion_tokens=int(usage.get("output_tokens", max(1, len(text) // 4))),
        )


class OpenAIProvider(LLMProvider):
    """Async adapter for OpenAI Chat Completions API (commonly used as secondary failover)."""

    name = "openai"

    def __init__(
        self,
        *,
        api_key: str,
        timeout_seconds: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._client = client

    async def complete(
        self,
        *,
        model: str,
        messages: list[ChatMessage],
        temperature: float,
        max_tokens: int,
    ) -> ProviderResponse:
        if not self._api_key:
            raise ProviderError(
                "OPENAI_API_KEY not configured",
                provider=self.name,
                status_code=503,
                retryable=True,
            )
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
        }
        try:
            if self._client is not None:
                resp = await self._client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers=headers,
                    json=body,
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.post(
                        "https://api.openai.com/v1/chat/completions",
                        headers=headers,
                        json=body,
                    )
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"OpenAI transport error: {exc}",
                provider=self.name,
                status_code=503,
                retryable=True,
            ) from exc

        if resp.status_code >= 400:
            raise ProviderError(
                f"OpenAI HTTP {resp.status_code}",
                provider=self.name,
                status_code=resp.status_code,
                retryable=resp.status_code in (429, 500, 502, 503, 504),
            )

        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        text = str((choice.get("message") or {}).get("content", ""))
        usage = data.get("usage") or {}
        return ProviderResponse(
            provider=self.name,
            model=str(data.get("model", model)),
            content=text,
            prompt_tokens=int(usage.get("prompt_tokens", estimate_prompt_tokens(messages))),
            completion_tokens=int(usage.get("completion_tokens", max(1, len(text) // 4))),
        )
