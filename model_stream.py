"""Accumulate one streaming attempt. Partial attempts never enter history."""

import json
import re
from dataclasses import dataclass
from uuid import uuid4


class StreamInterrupted(Exception):
    """The upstream ended or failed before a complete assistant turn."""


@dataclass
class Reply:
    message: dict
    usage: dict
    finish_reason: str

    @property
    def text(self):
        return re.sub(r"<think>.*?(?:</think>|$)", "", self.message["content"] or "", flags=re.S).strip()

    @property
    def calls(self):
        return self.message.get("tool_calls", [])


def usage(input_tokens, output_tokens, read=0, write=0):
    return dict(input_tokens=input_tokens, output_tokens=output_tokens, cache_read_tokens=read,
                cache_write_tokens=write, calls=1)


def call(name, arguments, call_id):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


def merge_chat(target, delta):
    """Join streamed strings, preserving opaque provider metadata on calls and messages."""
    for k, value in delta.items():
        if value is None or (k == "role" and not value):
            continue
        if isinstance(value, dict):
            merge_chat(target.setdefault(k, {}), value)
        elif k == "thinking_blocks":
            blocks = target.setdefault(k, [])
            for block in value:
                if (blocks and blocks[-1].get("type") == block.get("type")
                        and not (blocks[-1].get("signature") or blocks[-1].get("data") or block.get("data"))):
                    merge_chat(blocks[-1], block)
                else:
                    blocks.append(dict(block))
        elif isinstance(value, list):
            target.setdefault(k, []).extend(value)
        elif k in ("content", "thinking", "reasoning", "reasoning_content", "arguments", "name"):
            target[k] = (target.get(k) or "") + value
        else:
            target[k] = value


class ChatStream:
    def __init__(self):
        self.message = {"role": "assistant", "content": ""}
        self.calls = {}
        self.usage = {}
        self.finish = None

    def feed(self, event):
        if info := event.get("usage"):
            detail = info.get("prompt_tokens_details") or {}
            self.usage = usage(info.get("prompt_tokens", 0), info.get("completion_tokens", 0),
                               detail.get("cached_tokens") or 0, detail.get("cache_creation_tokens") or 0)
        for choice in event.get("choices", []):
            if choice.get("index", 0) != 0:
                continue
            delta = choice.get("delta") or choice.get("message") or {}
            merge_chat(self.message, {k: v for k, v in delta.items() if k != "tool_calls"})
            for i, fragment in enumerate(delta.get("tool_calls") or []):
                dest = self.calls.setdefault(fragment.get("index", i), {})
                merge_chat(dest, {k: v for k, v in fragment.items() if k != "index"})
            self.finish = choice.get("finish_reason") or self.finish

    def reply(self):
        if not self.finish:
            raise StreamInterrupted("chat stream ended before finish_reason")
        if self.calls and self.finish != "length":
            values = [self.calls[i] for i in sorted(self.calls)]
            if any(not (c.get("id") and c.get("function", {}).get("name")) for c in values):
                raise StreamInterrupted("incomplete function call")
            self.message["tool_calls"] = values
        return Reply(self.message, self.usage, self.finish)


class GeminiStream:
    def __init__(self):
        self.parts = []
        self.usage = {}
        self.finish = None

    def feed(self, event):
        if info := event.get("usageMetadata"):
            prompt = info.get("promptTokenCount", 0)
            generated = info.get("candidatesTokenCount", 0) + info.get("thoughtsTokenCount", 0)
            self.usage = usage(prompt, generated, info.get("cachedContentTokenCount", 0))
        for candidate in event.get("candidates", []):
            if candidate.get("index", 0) == 0:
                self.parts.extend(candidate.get("content", {}).get("parts", []))
                self.finish = candidate.get("finishReason") or self.finish
        if not self.finish:
            self.finish = event.get("promptFeedback", {}).get("blockReason")

    def reply(self):
        if not self.finish:
            raise StreamInterrupted("Gemini stream ended before finishReason")
        parts = self.parts
        if self.finish == "MAX_TOKENS":
            parts = [p for p in parts if "functionCall" not in p]
        message = {"role": "assistant", "content": "".join(
            p.get("text", "") for p in parts if not p.get("thought")), "_gemini_parts": parts}
        calls = []
        for part in parts:
            if f := part.get("functionCall"):
                calls.append(call(f["name"], f.get("args", {}), f.get("id") or uuid4().hex))
        if calls:
            message["tool_calls"] = calls
        return Reply(message, self.usage, self.finish)


class AnthropicStream:
    def __init__(self):
        self.blocks = {}
        self.inputs = {}
        self.raw_usage = {}
        self.finish = None
        self.stopped = False

    @property
    def usage(self):
        if not self.raw_usage:
            return {}
        info = self.raw_usage
        read, write = info.get("cache_read_input_tokens", 0), info.get("cache_creation_input_tokens", 0)
        return usage(info.get("input_tokens", 0) + read + write, info.get("output_tokens", 0), read, write)

    def feed(self, event):
        kind = event["type"]
        if kind in ("message", "message_start"):
            msg = event.get("message", event)
            self.raw_usage.update(msg.get("usage") or {})
            if kind == "message":
                self.blocks = dict(enumerate(msg["content"]))
                self.finish = msg.get("stop_reason")
                self.stopped = True
        elif kind == "content_block_start":
            self.blocks[event["index"]] = dict(event["content_block"])
        elif kind == "content_block_delta":
            index, delta = event["index"], event["delta"]
            if delta["type"] == "input_json_delta":
                self.inputs[index] = self.inputs.get(index, "") + delta["partial_json"]
            else:
                field = {"text_delta": "text", "thinking_delta": "thinking",
                         "signature_delta": "signature"}.get(delta["type"])
                if field:
                    block = self.blocks[index]
                    block[field] = block.get(field, "") + delta[field]
        elif kind == "message_delta":
            self.raw_usage.update(event.get("usage") or {})
            self.finish = event["delta"].get("stop_reason") or self.finish
        elif kind == "message_stop":
            self.stopped = True

    def reply(self):
        if not (self.stopped and self.finish):
            raise StreamInterrupted("Anthropic stream ended before message_stop")
        blocks = [self.blocks[i] for i in sorted(self.blocks)]
        if self.finish == "max_tokens":
            blocks = [b for b in blocks if b["type"] != "tool_use"]
        else:
            for i, args in self.inputs.items():
                self.blocks[i]["input"] = json.loads(args)
        message = {"role": "assistant", "content": "".join(
            b["text"] for b in blocks if b["type"] == "text"), "_anthropic_blocks": blocks}
        calls = [call(b["name"], b["input"], b["id"]) for b in blocks if b["type"] == "tool_use"]
        if calls:
            message["tool_calls"] = calls
        return Reply(message, self.usage, self.finish)
