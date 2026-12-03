# SPDX-License-Identifier: Apache-2.0
"""Task-local MCP discovery and calls, transported by the evaluator's HTTP bridge."""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from taskbridge import Session


class MCPError(ValueError):
    """An MCP request failed or did not produce a matching JSON-RPC result."""


def _messages(body: bytes, content_type: str):
    if content_type.split(";")[0].strip().lower() == "text/event-stream":
        lines = []
        for line in [*body.decode("utf-8-sig").splitlines(), ""]:
            if line.startswith("data:"):
                lines.append(line[5:].removeprefix(" "))
            elif not line and lines:
                yield json.loads("\n".join(lines))
                lines.clear()
    else:
        yield json.loads(body)


class _Server:
    def __init__(self, session: Session, url: str):
        self.session, self.url = session, url
        self.headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        self.ids = itertools.count(1)
        self.tools: dict[str, dict] | None = None
        self.lock = asyncio.Lock()

    async def rpc(self, method: str, params=None, *, notify=False):
        request = {"jsonrpc": "2.0", "method": method}
        if not notify:
            request["id"] = next(self.ids)
        if params is not None:
            request["params"] = params
        reply = await self.session.http(self.url, "POST", dict(self.headers), json.dumps(request).encode())
        if reply["status"] == 404 and "Mcp-Session-Id" in self.headers:
            # MCP uses 404 for a terminated session. Reinitialize on the next
            # operation and let the caller decide whether to repeat a mutation.
            self.tools = None
            self.headers.pop("Mcp-Session-Id")
            self.headers.pop("MCP-Protocol-Version", None)
            raise MCPError(f"{method}: MCP session expired; search again to reconnect")
        if not 200 <= reply["status"] < 300:
            raise MCPError(f"{method}: HTTP {reply['status']}")
        if reply.get("truncated"):
            raise MCPError(f"{method}: response exceeds task bridge limit")
        headers = {k.lower(): v for k, v in reply["headers"].items()}
        if method == "initialize" and "mcp-session-id" in headers:
            self.headers["Mcp-Session-Id"] = headers["mcp-session-id"]
        if notify:
            return
        for event in _messages(reply["body"], headers.get("content-type", "")):
            for answer in event if isinstance(event, list) else [event]:
                if answer.get("jsonrpc") != "2.0" or answer.get("id") != request["id"]:
                    continue
                if "error" in answer:
                    raise MCPError(f"{method}: {answer['error']}")
                return answer["result"]
        raise MCPError(f"{method}: missing JSON-RPC reply for id {request['id']}")

    async def catalog(self):
        async with self.lock:
            if self.tools is None:
                if "MCP-Protocol-Version" not in self.headers:
                    init = await self.rpc("initialize", {
                        "protocolVersion": "2025-06-18",
                        "clientInfo": {"name": "ple-harness", "version": "1.0"},
                        "capabilities": {},
                    })
                    self.headers["MCP-Protocol-Version"] = init["protocolVersion"]
                    try:
                        await self.rpc("notifications/initialized", notify=True)
                    except MCPError:
                        self.headers.pop("MCP-Protocol-Version", None)
                        self.headers.pop("Mcp-Session-Id", None)
                        raise
                tools, cursors, params = {}, set(), {}
                while True:
                    page = await self.rpc("tools/list", params)
                    tools.update((tool["name"], tool) for tool in page["tools"])
                    cursor = page.get("nextCursor")
                    if not cursor:
                        break
                    if cursor in cursors:
                        raise MCPError("tools/list: server repeated a pagination cursor")
                    cursors.add(cursor)
                    params = {"cursor": cursor}
                self.tools = tools
        return self.tools


@dataclass
class MCPResult:
    text: str
    images: list[tuple[str, bytes]]
    is_error: bool


class MCPTools:
    def __init__(self, session: Session):
        self.servers = {
            spec["name"]: _Server(session, spec["url"]) for spec in session.mcp_servers
            if spec.get("transport", "streamable-http") == "streamable-http"
        }

    async def search(self, query: str, limit: int = 8, offset: int = 0) -> list[dict]:
        """Rank names and descriptions locally; even a blank browse is paginated."""
        terms = set(re.findall(r"[^\W_]+", query.casefold()))
        matches = []
        for server, connection in self.servers.items():
            for name, tool in (await connection.catalog()).items():
                description = tool.get("description", "")
                score = sum(4 * (t in name.casefold()) + (t in description.casefold()) for t in terms)
                score += int(query.strip().casefold() == server.casefold())
                if terms and not score:
                    continue
                summary = {"server": server, "name": name, "description": description[:200]}
                matches.append((-score, server, name, summary))
        matches.sort(key=lambda row: row[:3])
        start = max(0, offset)
        return [row[-1] for row in matches[start:start + min(max(limit, 1), 16)]]

    async def describe(self, server: str, name: str) -> dict:
        """Expand exactly one schema chosen by the model."""
        if server not in self.servers:
            raise MCPError(f"Unknown MCP server {server!r}")
        catalog = await self.servers[server].catalog()
        if name not in catalog:
            raise MCPError(f"Unknown tool {name!r} on {server!r}; search its catalog")
        tool = catalog[name]
        description = {"server": server, "name": name, "description": tool.get("description", ""),
                       "inputSchema": tool["inputSchema"]}
        if "annotations" in tool:
            description["annotations"] = tool["annotations"]
        return description

    async def call(self, server: str, name: str, arguments: dict) -> MCPResult:
        await self.describe(server, name)
        connection = self.servers[server]
        result = await connection.rpc("tools/call", {"name": name, "arguments": arguments})
        content = []
        for block in result.get("content", []):
            if block.get("type") == "resource_link" and block.get("mimeType", "").startswith("image/"):
                data = await connection.rpc("resources/read", {"uri": block["uri"]})
                content.extend({"type": "resource", "resource": item} for item in data["contents"])
            else:
                content.append(block)
        return _result(content, result.get("structuredContent"), bool(result.get("isError")))


def _result(content: list, structured, is_error: bool) -> MCPResult:
    """Preserve image bytes separately, including embedded resources and structured results."""
    images, labels = [], {}

    def store_image(mime, encoded):
        if encoded not in labels:
            images.append((mime, base64.b64decode(encoded, validate=True)))
            labels[encoded] = f"[image {len(images)}: {mime}]"
        return labels[encoded]

    def extract(value):
        if isinstance(value, list):
            return [extract(v) for v in value]
        if isinstance(value, str):
            return re.sub(r"data:(image/[\w.+-]+);base64,([A-Za-z\d+/]+={0,2})",
                          lambda m: store_image(m[1], m[2]), value)
        if not isinstance(value, dict):
            return value
        mime = value.get("mimeType") or value.get("mime_type") or ""
        binary_field = "blob" if "blob" in value else "data"
        if isinstance(mime, str) and mime.startswith("image/") and binary_field in value:
            encoded = value[binary_field]
            return {**{k: extract(v) for k, v in value.items() if k != binary_field},
                    "image": store_image(mime, encoded)}
        if "blob" in value:  # An embedded non-image binary resource remains addressable by URI.
            return {k: extract(v) for k, v in value.items() if k != "blob"}
        if value.get("type") == "audio":
            return {k: extract(v) for k, v in value.items() if k != "data"}
        return {k: extract(v) for k, v in value.items()}

    cleaned = extract(content)
    pieces = [block["text"] if block.get("type") == "text" else json.dumps(block, ensure_ascii=False)
              for block in cleaned]
    if structured is not None:
        pieces.append(json.dumps(extract(structured), ensure_ascii=False))
    text = "\n".join(pieces)
    # Some servers mirror structured results inside a text block as JSON.
    for encoded, label in labels.items():
        if encoded:
            text = text.replace(encoded, label)
    return MCPResult(text, images, is_error)
