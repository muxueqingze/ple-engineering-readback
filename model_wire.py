"""Encode a task-local conversation for the declared model's API."""

from itertools import groupby


def tool_groups(history):
    """All sibling tool results must precede the next user/assistant turn."""
    for is_tool, entries in groupby(history, key=lambda m: m["role"] == "tool"):
        batch = list(entries)
        if is_tool:
            yield batch
        else:
            yield from batch


def chat_messages(history, claude=False):
    messages = []
    for entry in tool_groups(history):
        if not isinstance(entry, list):
            messages.append({k: v for k, v in entry.items() if not k.startswith("_")})
            continue
        visual = []
        for tool in entry:
            messages.append({"role": "tool", "tool_call_id": tool["tool_call_id"],
                             "content": tool["content"]})
            for image in tool.get("images", []):
                visual.append({"type": "text", "text": f"Image from {tool['name']} ({tool['tool_call_id']}):"})
                uri = f"data:{image['mime_type']};base64,{image['data']}"
                visual.append({"type": "image_url", "image_url": {"url": uri}})
        if visual:
            messages.append({"role": "user", "content": visual})
    if claude:
        for i in {0, len(messages) - 1}:
            message = messages[i]
            content = message.get("content")
            if isinstance(content, str) and content:
                content = [{"type": "text", "text": content}]
            if isinstance(content, list) and content:
                message["content"] = [*content[:-1], {**content[-1], "cache_control": {"type": "ephemeral"}}]
    return messages


def add_turn(history, role, field, blocks):
    if history and history[-1]["role"] == role:
        history[-1][field].extend(blocks)
    else:
        history.append({"role": role, field: list(blocks)})


def gemini_payload(messages, tools, max_tokens):
    system = []
    contents = []
    # Gemini may omit function IDs. Return the exact ID only if one was supplied.
    native_ids = {}
    for entry in tool_groups(messages):
        if isinstance(entry, list):
            parts, images = [], []
            for tool in entry:
                response = {"name": tool["name"], "response": {"output": tool["content"]}}
                if native_ids.get(tool["tool_call_id"]):
                    response["id"] = native_ids[tool["tool_call_id"]]
                parts.append({"functionResponse": response})
                for img in tool.get("images", []):
                    images.extend([{"text": f"Image from {tool['name']} ({tool['tool_call_id']})"},
                                   {"inlineData": {"mimeType": img["mime_type"], "data": img["data"]}}])
            add_turn(contents, "user", "parts", parts + images)
        elif entry["role"] == "system":
            system.append({"text": entry["content"]})
        elif entry["role"] == "assistant":
            parts = entry["_gemini_parts"]
            calls = [part["functionCall"] for part in parts if "functionCall" in part]
            for canonical, native in zip(entry.get("tool_calls", []), calls):
                native_ids[canonical["id"]] = native.get("id")
            add_turn(contents, "model", "parts", parts)
        else:
            add_turn(contents, "user", "parts", [{"text": entry["content"]}])
    body = {"contents": contents, "generationConfig": {"maxOutputTokens": max_tokens}}
    if system:
        body["systemInstruction"] = {"parts": system}
    if tools:
        body["tools"] = [{"functionDeclarations": [
            {"name": f["name"], "description": f.get("description", ""),
             "parametersJsonSchema": f["parameters"]} for f in tools]}]
    return body


def anthropic_payload(model, messages, tools, max_tokens):
    system, history = [], []
    for entry in tool_groups(messages):
        if isinstance(entry, list):
            results = []
            for tool in entry:
                blocks = [{"type": "text", "text": tool["content"]}] if tool["content"] else []
                for img in tool.get("images", []):
                    blocks.append({"type": "image", "source": {
                        "type": "base64", "media_type": img["mime_type"], "data": img["data"]}})
                results.append({"type": "tool_result", "tool_use_id": tool["tool_call_id"],
                                "content": blocks})
            add_turn(history, "user", "content", results)
        elif entry["role"] == "system":
            system.append({"type": "text", "text": entry["content"]})
        elif entry["role"] == "assistant":
            add_turn(history, "assistant", "content", entry["_anthropic_blocks"])
        else:
            add_turn(history, "user", "content", [{"type": "text", "text": entry["content"]}])
    cache = {"type": "ephemeral"}
    if system:
        system[-1]["cache_control"] = cache
    if history and history[-1]["role"] == "user":
        blocks = history[-1]["content"]
        blocks[-1] = {**blocks[-1], "cache_control": cache}
    body = {"model": model, "messages": history, "stream": True, "max_tokens": max_tokens}
    if system:
        body["system"] = system
    if tools:
        body["tools"] = [{"name": f["name"], "description": f.get("description", ""),
                          "input_schema": f["parameters"]} for f in tools]
    return body
