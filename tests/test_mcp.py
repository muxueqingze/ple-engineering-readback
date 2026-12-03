# SPDX-License-Identifier: Apache-2.0
import asyncio
import base64
import json
import unittest

from mcp_tools import MCPError, MCPTools


class Bridge:
    mcp_servers = [{"name": "drawings", "url": "http://127.0.0.1:9123/mcp/",
                    "transport": "streamable-http"}]

    def __init__(self):
        self.requests = []
        self.notification_status = 202
        self.cycle = False
        self.expired = False
        self.wrong_id = False
        self.image = b"unit-test-image-content"

    async def http(self, url, method, headers, body):
        assert url == self.mcp_servers[0]["url"] and method == "POST"
        assert headers["Accept"] == "application/json, text/event-stream"
        msg = json.loads(body)
        name = msg["method"]
        assert msg["jsonrpc"] == "2.0"
        self.requests.append(name)
        if name == "initialize":
            assert "Mcp-Session-Id" not in headers
            assert "MCP-Protocol-Version" not in headers
            assert msg["params"]["protocolVersion"] == "2025-06-18"
            return self.reply(msg, {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}},
                              headers={"mCP-SeSSion-ID": "abc"})
        assert headers["Mcp-Session-Id"] == "abc"
        assert headers["MCP-Protocol-Version"] == "2025-03-26"
        if self.expired:
            return {"status": 404, "headers": {}, "body": b""}
        if name == "notifications/initialized":
            assert "id" not in msg
            return {"status": self.notification_status, "headers": {}, "body": b""}
        if name == "tools/list":
            desc = {"name": "crop", "description": "Take a crop from a drawing.",
                    "inputSchema": {"type": "object", "properties": {"bbox": {"type": "array"}}},
                    "annotations": {"readOnlyHint": True}}
            tools = [{"name": f"catalog_{i:03d}", "description": "Inventory entry.",
                      "inputSchema": {"type": "object", "description": "schema-marker" * 100}}
                     for i in range(250)]
            result = {"tools": tools, "nextCursor": "second"} if not msg["params"] else {"tools": [desc]}
            if self.cycle:
                result["nextCursor"] = "second"
            return self.reply(msg, result, sse=True)
        if name == "tools/call":
            assert msg["params"] == {"name": "crop", "arguments": {"bbox": [20, 30, 40, 50]}}
            return self.reply(msg, {"content": [
                {"type": "text", "text": "See the specified crop."},
                {"type": "resource_link", "uri": "drawing:crop.1", "mimeType": "image/png"},
            ], "structuredContent": {"view": "data:image/png;base64," + base64.b64encode(self.image).decode()}})
        if name == "resources/read":
            assert msg["params"] == {"uri": "drawing:crop.1"}
            return self.reply(msg, {"contents": [{"uri": "drawing:crop.1", "mimeType": "image/png",
                                                "blob": base64.b64encode(self.image).decode()}]})
        raise AssertionError(name)

    def reply(self, msg, result, *, sse=False, headers=None):
        answer = {"jsonrpc": "2.0", "id": msg["id"] + int(self.wrong_id), "result": result}
        if sse:
            # Unrelated notification, comment heartbeat, and a multiline data field.
            payload = ': tick\r\n\r\ndata: {"jsonrpc":"2.0","method":"notifications/message"}\r\n\r\n'
            payload += "event: message\r\n" + "\r\n".join(
                "data: " + line for line in json.dumps(answer, indent=1).splitlines()) + "\r\n\r\n"
            mime = "text/event-stream; charset=utf-8"
        else:
            payload, mime = json.dumps(answer), "application/json"
        return {"status": 200, "headers": {"Content-Type": mime, **(headers or {})},
                "body": payload.encode(), "truncated": False}


class MCPTests(unittest.IsolatedAsyncioTestCase):
    async def test_lazy_discovery_and_pagination(self):
        bridge = Bridge()
        tools = MCPTools(bridge)
        self.assertEqual(bridge.requests, [])
        found, browsed = await asyncio.gather(tools.search("drawing crop"), tools.search("", 1000, 220))
        self.assertEqual(found, [{"server": "drawings", "name": "crop", "description": "Take a crop from a drawing."}])
        self.assertEqual(len(browsed), 16)
        self.assertEqual(browsed[0]["name"], "catalog_220")
        self.assertNotIn("schema-marker", json.dumps(browsed))
        selected = await tools.describe("drawings", "crop")
        self.assertIn("bbox", selected["inputSchema"]["properties"])
        self.assertTrue(selected["annotations"]["readOnlyHint"])
        self.assertEqual(bridge.requests, ["initialize", "notifications/initialized", "tools/list", "tools/list"])
        with self.assertRaisesRegex(MCPError, "Unknown tool"):
            await tools.call("drawings", "unknown", {})
        self.assertNotIn("tools/call", bridge.requests)

    async def test_resource_link_and_structured_image(self):
        bridge = Bridge()
        result = await MCPTools(bridge).call("drawings", "crop", {"bbox": [20, 30, 40, 50]})
        self.assertFalse(result.is_error)
        self.assertEqual(result.images, [("image/png", bridge.image)])
        self.assertNotIn(base64.b64encode(bridge.image).decode(), result.text)
        self.assertIn("[image 1: image/png]", result.text)
        self.assertEqual(bridge.requests[-2:], ["tools/call", "resources/read"])

    async def test_notification_failure_stops_handshake(self):
        bridge = Bridge()
        bridge.notification_status = 403
        tools = MCPTools(bridge)
        with self.assertRaisesRegex(MCPError, "HTTP 403"):
            await tools.search("crop")
        self.assertNotIn("tools/list", bridge.requests)
        bridge.notification_status = 202
        self.assertEqual((await tools.search("crop"))[0]["name"], "crop")

    async def test_rejects_foreign_rpc_reply(self):
        bridge = Bridge()
        bridge.wrong_id = True
        with self.assertRaisesRegex(MCPError, "missing JSON-RPC reply"):
            await MCPTools(bridge).search("")

    async def test_expired_session_discards_catalog_without_repeating_call(self):
        bridge = Bridge()
        tools = MCPTools(bridge)
        await tools.search("crop")
        bridge.expired = True
        with self.assertRaisesRegex(MCPError, "expired"):
            await tools.call("drawings", "crop", {"bbox": [20, 30, 40, 50]})
        self.assertEqual(bridge.requests.count("tools/call"), 1)
        bridge.expired = False
        await tools.search("crop")
        self.assertEqual(bridge.requests.count("initialize"), 2)

    async def test_rejects_pagination_cycle(self):
        bridge = Bridge()
        bridge.cycle = True
        with self.assertRaisesRegex(MCPError, "pagination cursor"):
            await MCPTools(bridge).search("crop")
