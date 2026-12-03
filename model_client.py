"""Cancellable streaming client for the evaluator's declared model endpoint."""

import asyncio
import json
import os
from urllib.parse import quote

import httpx

from model_stream import AnthropicStream, ChatStream, GeminiStream, StreamInterrupted
from model_wire import anthropic_payload, chat_messages, gemini_payload


class ModelError(RuntimeError):
    """The declared model rejected the request or exhausted transport retries."""


async def events(response):
    if response.headers.get("content-type", "").split(";")[0].strip() == "application/json":
        yield json.loads(await response.aread())
        return
    lines = []
    async for line in response.aiter_lines():
        if line.startswith("data:"):
            lines.append(line[5:].removeprefix(" "))
        elif not line and lines:
            data = "\n".join(lines)
            lines.clear()
            if data == "[DONE]":
                return
            yield json.loads(data)
    if lines:
        raise StreamInterrupted("incomplete SSE event")


def _default_protocol(model: str) -> str:
    if model.startswith("gemini") and os.getenv("GOOGLE_GEMINI_BASE_URL"):
        return "gemini"
    if model.startswith("claude") and os.getenv("ANTHROPIC_BASE_URL"):
        return "anthropic"
    return "openai"


class ModelClient:
    def __init__(self, on_usage=None):
        self.model = os.environ.get("MODEL_NAME") or os.environ["MODEL_API"].split("/", 1)[1]
        self.protocol = os.getenv("PLE_MODEL_PROTOCOL") or _default_protocol(self.model)
        self.max_tokens = int(os.getenv("PLE_MAX_OUTPUT_TOKENS", "32000"))
        self.on_usage = on_usage
        self.attempt_count = 0
        self.headers = {"Accept": "text/event-stream"}
        if self.protocol == "openai":
            base = os.environ.get("MODEL_BASE_URL") or os.environ["OPENAI_BASE_URL"]
            self.url = base.rstrip("/") + "/chat/completions"
            key = os.getenv("MODEL_API_KEY") or os.getenv("OPENAI_API_KEY")
            if key:
                self.headers["Authorization"] = "Bearer " + key
        elif self.protocol == "gemini":
            base = os.environ["GOOGLE_GEMINI_BASE_URL"].rstrip("/")
            self.url = f"{base}/v1beta/models/{quote(self.model, safe='')}:streamGenerateContent?alt=sse"
            if key := os.getenv("GEMINI_API_KEY"):
                self.headers["x-goog-api-key"] = key
        elif self.protocol == "anthropic":
            self.url = os.environ["ANTHROPIC_BASE_URL"].rstrip("/") + "/v1/messages"
            self.headers["anthropic-version"] = "2023-06-01"
            if key := os.getenv("ANTHROPIC_API_KEY"):
                self.headers["x-api-key"] = key
        else:
            raise ValueError(f"unknown PLE_MODEL_PROTOCOL {self.protocol!r}")

    async def __aenter__(self):
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(1750, connect=20))
        return self

    async def __aexit__(self, *exc):
        await self.http.aclose()

    def request(self, messages, tools):
        functions = [t["function"] for t in tools]
        if self.protocol == "gemini":
            return GeminiStream, gemini_payload(messages, functions, self.max_tokens)
        if self.protocol == "anthropic":
            return AnthropicStream, anthropic_payload(self.model, messages, functions, self.max_tokens)
        body = {"model": self.model, "stream": True, "stream_options": {"include_usage": True},
                "messages": chat_messages(messages, claude=self.model.startswith("claude")),
                "max_tokens": self.max_tokens}
        if tools:
            body["tools"] = tools
        return ChatStream, body

    async def complete(self, messages, tools):
        """Retry only transient failures; caller's task deadline covers backoff and I/O."""
        new_stream, payload = self.request(messages, tools)
        for attempt in range(3):
            stream = new_stream()
            self.attempt_count += 1
            try:
                async with self.http.stream("POST", self.url, json=payload, headers=self.headers) as response:
                    if response.status_code == 429 or 500 <= response.status_code <= 599:
                        raise StreamInterrupted(f"upstream HTTP {response.status_code}")
                    if response.is_error:
                        # Upstream validation errors can echo task content. Keep the exception local.
                        detail = (await response.aread()).decode("utf-8", "replace")
                        raise ModelError(f"upstream HTTP {response.status_code}: {detail[:500]}")
                    async for event in events(response):
                        if error := event.get("error"):
                            kind = str(error.get("type", "")) if isinstance(error, dict) else ""
                            code = str(error.get("code", "")) if isinstance(error, dict) else ""
                            if kind in ("invalid_request_error", "authentication_error", "permission_error") or code in ("400", "401", "403"):
                                raise ModelError(f"upstream stream error {kind} {code}")
                            raise StreamInterrupted("upstream stream error")
                        stream.feed(event)
                    return stream.reply()
            except (httpx.TransportError, StreamInterrupted, json.JSONDecodeError) as exc:
                if attempt == 2:
                    raise ModelError(f"model transport failed after {attempt + 1} attempts: {type(exc).__name__}") from exc
            finally:
                info = stream.usage
                if self.on_usage and info:
                    await self.on_usage(self.model, info["input_tokens"], info["output_tokens"],
                                        info["cache_read_tokens"])
            await asyncio.sleep(2 ** attempt)
