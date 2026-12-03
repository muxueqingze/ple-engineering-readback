"""Exercise each model API against an HTTP server, including literal wire replay."""

import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from model_client import ModelClient, ModelError


class Proxy:
    def __init__(self, answers):
        self.answers = iter(answers)
        self.requests = []

    async def handle(self, reader, writer):
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
            fields = {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in header[1:] if line)}
            body = json.loads(await reader.readexactly(int(fields["content-length"])))
            self.requests.append((header[0], fields, body))
            status, events = next(self.answers)
            data = "".join("data: " + json.dumps(event) + "\n\n" for event in events).encode()
            writer.write(f"HTTP/1.1 {status} Mock\r\nContent-Type: text/event-stream\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.url = "http://127.0.0.1:" + str(self.server.sockets[0].getsockname()[1])
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    def environment(self, protocol):
        models = {"anthropic": "claude-opus-5-5", "openai": "gemini-4-neon", "gemini": "gemini-4-neon"}
        return patch.dict(os.environ, {"MODEL_NAME": models[protocol], "PLE_MODEL_PROTOCOL": protocol,
                                       "MODEL_BASE_URL": self.url + "/v1", "MODEL_API_KEY": "test",
                                       "GOOGLE_GEMINI_BASE_URL": self.url, "GEMINI_API_KEY": "test",
                                       "ANTHROPIC_BASE_URL": self.url, "ANTHROPIC_API_KEY": "test",
                                       "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"})


TASK = [{"role": "system", "content": "Read the drawing."}, {"role": "user", "content": "Find the diameter."}]
TOOLS = [{"type": "function", "function": {"name": "crop", "description": "Render a crop.",
                                          "parameters": {"type": "object", "properties": {"x": {"type": "integer"}}}}}]
IMAGE = {"mime_type": "image/png", "data": "aW1hZ2U="}


def result(reply):
    return {"role": "tool", "tool_call_id": reply.calls[0]["id"], "name": "crop",
            "content": "viewport 4", "images": [IMAGE]}


def chat(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def ac_start(i, block):
    return {"type": "content_block_start", "index": i, "content_block": block}


def ac_delta(i, kind, **fields):
    return {"type": "content_block_delta", "index": i, "delta": {"type": kind, **fields}}


def gemini(parts, finish=None, usage=None):
    candidate = {"content": {"role": "model", "parts": parts}}
    if finish:
        candidate["finishReason"] = finish
    return {"candidates": [candidate], "usageMetadata": usage or {}}


class ModelWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_retry_discards_partial_then_replays_call_metadata_and_image(self):
        interrupted = [chat({"content": "discard"}), {"choices": [], "usage": {"prompt_tokens": 3}}]
        signature = {"google": {"thought_signature": "signed-token"}}
        complete = [
            chat({"reasoning_content": "r", "thinking_blocks": [{"type": "thinking", "thinking": "a"}],
                  "tool_calls": [{"index": 0, "id": "t1", "type": "function", "extra_content": signature,
                                  "function": {"name": "crop", "arguments": "{\"x\":"}}]}),
            chat({"reasoning_content": "2", "thinking_blocks": [{"type": "thinking", "signature": "s"}],
                  "tool_calls": [{"index": 0, "function": {"arguments": "4}"}}]}, "tool_calls"),
            {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 5,
                                      "prompt_tokens_details": {"cached_tokens": 9}}}]
        reported = AsyncMock()
        async with Proxy([(200, interrupted), (200, complete), (200, [chat({"content": "24 mm"}, "stop")])]) as p:
            with p.environment("openai"):
                async with ModelClient(on_usage=reported) as client:
                    reply = await client.complete(TASK, TOOLS)
                    self.assertEqual(reply.text, "")
                    self.assertEqual(reply.usage["cache_read_tokens"], 9)
                    self.assertEqual(json.loads(reply.calls[0]["function"]["arguments"]), {"x": 4})
                    final = await client.complete([*TASK, reply.message, result(reply)], TOOLS)
            self.assertEqual(final.text, "24 mm")
            self.assertEqual(p.requests[0][2], p.requests[1][2])
            path, headers, req = p.requests[-1]
            self.assertEqual(path, "POST /v1/chat/completions HTTP/1.1")
            self.assertEqual(headers["authorization"], "Bearer test")
            assistant, tool, visual = req["messages"][-3:]
            self.assertEqual(assistant["reasoning_content"], "r2")
            self.assertEqual(assistant["thinking_blocks"], [{"type": "thinking", "thinking": "a", "signature": "s"}])
            self.assertEqual(assistant["tool_calls"][0]["extra_content"], signature)
            self.assertEqual(tool["content"], "viewport 4")
            self.assertEqual(visual["content"][-1]["image_url"]["url"], "data:image/png;base64," + IMAGE["data"])
            self.assertEqual([c.args[1:] for c in reported.await_args_list], [(3, 0, 0), (20, 5, 9)])

    async def test_gemini_replays_native_parts_ids_and_inline_data(self):
        parts = [{"text": "reasoning", "thought": True},
                 {"functionCall": {"id": "g1", "name": "crop", "args": {"x": 4}}, "thoughtSignature": "opaque"}]
        metadata = {"promptTokenCount": 40, "cachedContentTokenCount": 17,
                    "candidatesTokenCount": 5, "thoughtsTokenCount": 6}
        async with Proxy([(200, [gemini(parts, "STOP", metadata)]),
                          (200, [gemini([{"text": "24 mm"}], "STOP")])]) as p:
            with p.environment("gemini"):
                async with ModelClient() as client:
                    reply = await client.complete(TASK, TOOLS)
                    self.assertEqual(reply.text, "")
                    self.assertEqual(reply.usage["output_tokens"], 11)
                    self.assertEqual(reply.usage["cache_read_tokens"], 17)
                    final = await client.complete([*TASK, reply.message, result(reply)], TOOLS)
            self.assertEqual(final.text, "24 mm")
            path, headers, req = p.requests[-1]
            self.assertIn("/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse", path)
            self.assertEqual(headers["x-goog-api-key"], "test")
            self.assertEqual(req["contents"][-2]["parts"], parts)
            responses = req["contents"][-1]["parts"]
            self.assertEqual(responses[0]["functionResponse"]["id"], "g1")
            self.assertEqual(responses[-1], {"inlineData": {"mimeType": "image/png", "data": IMAGE["data"]}})

    async def test_anthropic_signed_blocks_cache_accounting_and_tool_images(self):
        start = {"type": "message_start", "message": {"usage": {"input_tokens": 30,
                 "cache_read_input_tokens": 17, "cache_creation_input_tokens": 2, "output_tokens": 1}}}
        last = [{"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 11}},
                {"type": "message_stop"}]
        stream = [start, ac_start(0, {"type": "thinking", "thinking": ""}),
                  ac_delta(0, "thinking_delta", thinking="reasoning"), ac_delta(0, "signature_delta", signature="secret"),
                  ac_start(1, {"type": "redacted_thinking", "data": "opaque"}),
                  ac_start(2, {"type": "tool_use", "id": "a1", "name": "crop", "input": {}}),
                  ac_delta(2, "input_json_delta", partial_json='{"x":'), ac_delta(2, "input_json_delta", partial_json="4}"), *last]
        final_stream = [ac_start(0, {"type": "text", "text": "24 mm"}),
                        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, {"type": "message_stop"}]
        async with Proxy([(200, stream), (200, final_stream)]) as p:
            with p.environment("anthropic"):
                async with ModelClient() as client:
                    reply = await client.complete(TASK, TOOLS)
                    self.assertEqual(reply.usage, {"input_tokens": 49, "cache_read_tokens": 17,
                                     "cache_write_tokens": 2, "output_tokens": 11, "calls": 1})
                    final = await client.complete([*TASK, reply.message, result(reply)], TOOLS)
            self.assertEqual(final.text, "24 mm")
            path, headers, req = p.requests[-1]
            self.assertIn("/v1/messages", path)
            self.assertEqual(headers["x-api-key"], "test")
            self.assertEqual(req["system"][-1]["cache_control"], {"type": "ephemeral"})
            blocks = req["messages"][-2]["content"]
            self.assertEqual(blocks[0], {"type": "thinking", "thinking": "reasoning", "signature": "secret"})
            self.assertEqual(blocks[1]["data"], "opaque")
            self.assertEqual(blocks[2]["input"], {"x": 4})
            tool = req["messages"][-1]["content"][0]
            self.assertEqual(tool["tool_use_id"], "a1")
            self.assertEqual(tool["content"][1]["source"], {"type": "base64", "media_type": "image/png", "data": IMAGE["data"]})

    async def test_http_400_is_terminal(self):
        async with Proxy([(400, [])]) as p:
            with p.environment("openai"):
                async with ModelClient() as client:
                    with self.assertRaisesRegex(ModelError, "HTTP 400"):
                        await client.complete(TASK, TOOLS)
                    self.assertEqual(client.attempt_count, 1)

    def test_auto_selects_native_protocol_from_evaluator_environment(self):
        with patch.dict(os.environ, {"MODEL_NAME": "gemini-4-neon", "GOOGLE_GEMINI_BASE_URL": "http://proxy:4000",
                                     "MODEL_BASE_URL": "http://proxy:4000/v1"}, clear=True):
            self.assertEqual(ModelClient().protocol, "gemini")
        with patch.dict(os.environ, {"MODEL_NAME": "claude-opus-5-5", "ANTHROPIC_BASE_URL": "http://proxy:4000",
                                     "MODEL_BASE_URL": "http://proxy:4000/v1"}, clear=True):
            self.assertEqual(ModelClient().protocol, "anthropic")
        with patch.dict(os.environ, {"MODEL_NAME": "glm-5.2", "MODEL_BASE_URL": "http://proxy:4000/v1"}, clear=True):
            self.assertEqual(ModelClient().protocol, "openai")
