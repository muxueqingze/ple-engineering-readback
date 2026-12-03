# SPDX-License-Identifier: Apache-2.0
"""Production entry point over loopback, real task files, two independent HTTP peers."""
import asyncio
import base64
import io
import json
import os
from pathlib import Path
import shlex
import socket
import sys
import tempfile
import time
import unittest
import zipfile
from contextlib import asynccontextmanager

import httpx
from PIL import Image
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

import taskbridge

ROOT = Path(__file__).resolve().parents[1]
# The entry and its tests can travel alone. Enable the actual evaluator parsers
# during a kit checkout run without making the production bundle import the kit.
KIT = None
if os.getenv("PLE_KIT_ROOT"):
    sys.path.insert(0, os.environ["PLE_KIT_ROOT"])
    from kit import protocol as KIT


def task(instruction, endpoints=(), seconds=60):
    if KIT:
        return KIT.task_message(session="offline", instruction=instruction, workdir="/app",
                                agent_timeout_sec=seconds, mcp_servers=list(endpoints))
    return {"type": "task", "protocol": 1, "instruction": instruction, "workdir": "/app",
            "session": "offline", "mcp_servers": list(endpoints),
            "limits": {"agent_timeout_sec": seconds, "max_write_bytes": 10000000,
                       "exec_timeout_sec": 600, "max_output_bytes": 100000}}


def event(call_or_text, i):
    if isinstance(call_or_text, str):
        delta, finish = {"content": call_or_text}, "stop"
    else:
        name, args = call_or_text
        delta = {"tool_calls": [{"index": 0, "id": f"call-{i}", "type": "function",
                                 "function": {"name": name, "arguments": json.dumps(args)}}]}
        finish = "tool_calls"
    payload = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
               "usage": {"prompt_tokens": 120, "completion_tokens": 8, "prompt_tokens_details": {"cached_tokens": 37}}}
    return ("data: " + json.dumps(payload) + "\n\ndata: [DONE]\n\n").encode()


class HTTPPeer:
    def __init__(self, handler):
        self.handler = handler
        self.handlers = set()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.receive, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        tasks = list(self.handlers)
        for active in tasks:
            active.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.server.wait_closed()

    async def receive(self, reader, writer):
        active = asyncio.current_task()
        self.handlers.add(active)
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
            fields = dict((k.lower(), v.strip()) for k, v in (s.split(":", 1) for s in header[1:] if s))
            data = json.loads(await reader.readexactly(int(fields["content-length"])))
            status, content_type, body = await self.handler(header[0], fields, data)
            writer.write(f"HTTP/1.1 {status} Mock\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\nMcp-Session-Id: mock-session\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            self.handlers.discard(active)


@asynccontextmanager
async def production(model_url):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = dict(os.environ, PORT=str(port), MODEL_BASE_URL=model_url + "/v1", MODEL_NAME="gemini-4-neon",
               MODEL_API_KEY="offline", PLE_MODEL_PROTOCOL="openai", NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
    process = await asyncio.create_subprocess_exec(sys.executable, "-B", str(ROOT / "serve.py"),
                    env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        ready = await asyncio.wait_for(process.stdout.readline(), 15)
        if ready.strip() != f"listening on {port}".encode():
            raise AssertionError((await process.stderr.read()).decode(errors="replace"))
        yield f"ws://127.0.0.1:{port}"
    finally:
        if process.returncode is None:
            process.terminate()
        await process.communicate()


class TaskContainer:
    def __init__(self, directory):
        self.root = Path(directory)
        self.frames = []
        self.usage = []
        self.logs = []
        self.chunks = []

    def path(self, name):
        path = (self.root / name.removeprefix("/app/")).resolve()
        assert path.is_relative_to(self.root)
        return path

    async def consume(self, ws, message):
        await ws.send(json.dumps(message))
        async with httpx.AsyncClient(trust_env=False) as http:
            async for frame in ws:
                assert isinstance(frame, str) and len(frame.encode()) <= taskbridge.MAX_FRAME
                req = KIT.parse_frame(frame) if KIT else json.loads(frame)
                kind = req["type"]
                self.frames.append(kind)
                if kind == "done":
                    return req["final_message"]
                if kind == "error":
                    raise AssertionError(req)
                if kind == "log":
                    self.logs.append(req["text"])
                    continue
                if kind == "usage":
                    if KIT:
                        KIT.check_usage(req)
                    self.usage.append(req)
                    continue
                if KIT:
                    KIT.check_request(req)
                if kind == "http":
                    assert any(s["url"] == req["url"] for s in message["mcp_servers"])
                    res = await http.request(req["method"], req["url"], headers=req["headers"],
                                             content=base64.b64decode(req["body_b64"]))
                    result = dict(ok=True, status=res.status_code, headers=dict(res.headers),
                                  body_b64=base64.b64encode(res.content).decode(), truncated=False)
                elif kind == "exec":
                    argv = shlex.split(req["command"])
                    assert argv[0:2] == ["python3", "-c"], argv[:2]
                    proc = await asyncio.create_subprocess_exec(sys.executable, "-B", *argv[1:],
                            cwd=self.root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                    out, _ = await proc.communicate()
                    result = dict(exit_code=proc.returncode, output=out[:100000].decode("utf-8", "replace"),
                                  timed_out=False, truncated=len(out) > 100000)
                elif kind == "write_file":
                    target = self.path(req["path"])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    block = base64.b64decode(req["content_b64"], validate=True)
                    assert len(block) <= message["limits"]["max_write_bytes"]
                    self.chunks.append((len(block), req["append"]))
                    with target.open("ab" if req["append"] else "wb") as stream:
                        stream.write(block)
                    result = dict(ok=True, size=target.stat().st_size)
                elif kind == "read_file":
                    raw = self.path(req["path"]).read_bytes()
                    result = dict(ok=True, size=len(raw), truncated=len(raw) > 10000000,
                                  content_b64=base64.b64encode(raw[:10000000]).decode())
                else:
                    raise AssertionError(kind)
                await ws.send(json.dumps({"type": "result", "id": req["id"], **result}))
        raise AssertionError("socket closed before done")


def make_book_command(formula, cached):
    # A tiny OOXML workbook generated inside the task directory, like a solver's script.
    from xml.sax.saxutils import escape
    parts = {
        "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
        "_rels/.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Load" sheetId="1" r:id="r1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1"><f>' + escape(formula) + '</f><v>' + cached + '</v></c></row></sheetData></worksheet>',
    }
    source = "import zipfile\nwith zipfile.ZipFile('load.xlsx','w') as z:\n"
    source += "\n".join(f" z.writestr({k!r},{v!r})" for k, v in parts.items())
    return shlex.join(["python3", "-c", source])


class HarnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_application_requires_actual_write_then_readback(self):
        selected = {"server": "mail", "arguments": {"id": "m42"}}
        quote = "Issued drawing"
        binding = {"requirement_id": "R1", "path": 'mcp:mail/get_message {"id": "m42"}', "needle": quote}
        sequence = [
            ("mcp_call", {**selected, "name": "mail_search"}),
            ("mcp_call", {**selected, "name": "get_message"}),
            ("bind_evidence", binding), "Sent.",
            ("mcp_call", {**selected, "name": "send_message"}),
            ("mcp_call", {**selected, "name": "get_message"}),
            ("bind_evidence", binding), "Sent and read back m42.",
        ]
        requests = []

        async def model(path, headers, data):
            idx = len(requests)
            requests.append(data)
            return 200, "text/event-stream", event(sequence[idx], idx)

        async def mcp(path, headers, data):
            method = data["method"]
            if method == "notifications/initialized":
                return 202, "text/plain", b""
            result = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
                      "tools/list": {"tools": [{"name": n, "inputSchema": {"type": "object"}}
                                               for n in ("mail_search", "get_message", "send_message")]},
                      "tools/call": {"content": [{"type": "text", "text": json.dumps({"id": "m42", "subject": quote})}]}}
            body = json.dumps({"jsonrpc": "2.0", "id": data["id"], "result": result[method]})
            return 200, "application/json", body.encode()

        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            async with HTTPPeer(model) as proxy, HTTPPeer(mcp) as apps, production(proxy.url) as url, connect(url, proxy=None) as ws:
                container = TaskContainer(folder)
                final = await asyncio.wait_for(container.consume(ws, task("Send an email confirming the drawing.", [
                    {"name": "mail", "url": apps.url + "/mcp", "transport": "streamable-http"}])), 15)
                self.assertEqual(final, sequence[-1])
                self.assertEqual(len(container.logs), 1)
                self.assertIn("missing_evidence", requests[4]["messages"][1]["content"])

    async def test_upstream_failure_after_save_is_error(self):
        async def model(path, headers, data):
            if any(m["role"] == "tool" for m in data["messages"]):
                return 400, "application/json", b'{"error":"bad request"}'
            return 200, "text/event-stream", event(("write_file", {"path": "out.md", "text": "draft"}), 0)

        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            async with HTTPPeer(model) as proxy, production(proxy.url) as url, connect(url, proxy=None) as ws:
                container = TaskContainer(folder)
                with self.assertRaisesRegex(AssertionError, "ModelError"):
                    await asyncio.wait_for(container.consume(ws, task("Deliver out.md and results.txt")), 12)
                self.assertEqual(container.frames[-1], "error")
                self.assertNotIn("done", container.frames)

    async def test_end_to_end_repair_and_images(self):
        calls, requests = [], []
        selected = {"server": "plans", "name": "get_factor"}
        sequence = [
            ("mcp_search", {"query": "factor"}), ("mcp_describe", selected),
            ("mcp_call", {**selected, "arguments": {}}),
            ("render_crop", {"path": "detail.png", "bbox": [4, 0, 8, 4]}),
            ("write_file", {"path": "memo.txt", "text": "Blue flange, load factor 1.5."}),
            "", "Both files complete.", ("exec", {"command": make_book_command("#REF!*1.5", "0")}),
            "Both files complete.", ("exec", {"command": make_book_command("20*1.5", "30")}),
            "Blue flange. Design load 30 kN. Saved memo.txt and load.xlsx.",
        ]

        async def model(path, headers, data):
            requests.append(data)
            idx = len(requests) - 1
            return 200, "text/event-stream", event(sequence[idx], idx)

        async def mcp(path, headers, data):
            method = data["method"]
            calls.append((method, headers))
            result = {"initialize": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
                      "tools/list": {"tools": [{"name": "get_factor", "description": "Read the flange factor",
                                   "inputSchema": {"type": "object", "description": "only-request-this-schema",
                                                   "properties": {}}}]},
                      "tools/call": {"content": [{"type": "text", "text": "load factor 1.5"}]}}
            if method == "notifications/initialized":
                return 202, "text/plain", b""
            msg = json.dumps({"jsonrpc": "2.0", "id": data["id"], "result": result[method]})
            return 200, "text/event-stream", ("data: " + msg + "\n\n").encode()

        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            drawing = Image.new("RGB", (8, 4), "red")
            drawing.paste("blue", (4, 0, 8, 4))
            drawing.save(Path(folder, "detail.png"))
            container = TaskContainer(folder)
            async with HTTPPeer(model) as proxy, HTTPPeer(mcp) as apps, production(proxy.url) as url:
                async with connect(url, proxy=None) as ws:
                    prompt = "Inspect the flange in detail.png and look up its design factor. Deliver memo.txt and load.xlsx."
                    msg = task(prompt, [{"name": "plans", "url": apps.url + "/mcp", "transport": "streamable-http"}])
                    final = await asyncio.wait_for(container.consume(ws, msg), 45)
            self.assertEqual(final, sequence[-1])
            self.assertEqual(Path(folder, "memo.txt").read_text(), "Blue flange, load factor 1.5.")
            with zipfile.ZipFile(Path(folder, "load.xlsx")) as book:
                self.assertIn(b"<f>20*1.5</f><v>30</v>", book.read("xl/worksheets/sheet1.xml"))
        self.assertEqual(len(container.logs), 3)
        self.assertIn("empty", requests[6]["messages"][1]["content"].lower())
        self.assertIn("missing file", requests[7]["messages"][1]["content"])
        self.assertIn("#REF!", requests[9]["messages"][1]["content"])
        self.assertEqual([m for m, h in calls], ["initialize", "notifications/initialized", "tools/list", "tools/call"])
        for _, h in calls[1:]:
            self.assertEqual((h["mcp-session-id"], h["mcp-protocol-version"]), ("mock-session", "2025-06-18"))
        self.assertNotIn("only-request-this-schema", json.dumps(requests[:2]))
        self.assertIn("only-request-this-schema", json.dumps(requests[2]))
        self.assertIn("detail.png", requests[0]["messages"][1]["content"])
        self.assertIn("load factor 1.5", json.dumps(requests[3]))
        visual = requests[4]["messages"][-1]["content"][-1]["image_url"]["url"]
        data = visual.split(",", 1)[1]
        with Image.open(io.BytesIO(base64.b64decode(data))) as image:
            self.assertEqual(image.size, (4, 4))
            self.assertGreater(image.getpixel((2, 2))[2], 240)
        self.assertFalse(any(data in m["content"] for m in requests[4]["messages"] if isinstance(m["content"], str)))
        self.assertEqual(len(container.usage), len(sequence))
        self.assertTrue(all(u["cache_read_tokens"] == 37 for u in container.usage))

    async def test_concurrent_cancel_retains_each_saved_result(self):
        stalled = {f"unit{i}.txt": asyncio.Event() for i in range(4)}

        async def model(path, headers, data):
            instruction = data["messages"][1]["content"].splitlines()[0]
            name = instruction.split()[-1]
            if any(m["role"] == "tool" for m in data["messages"]):
                stalled[name].set()
                await asyncio.Future()
            return 200, "text/event-stream", event(("write_file", {"path": name, "text": name}), 0)

        async def check(url, name):
            with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
                container = TaskContainer(folder)
                async with connect(url, proxy=None) as ws:
                    running = asyncio.create_task(container.consume(ws, task("Deliver " + name)))
                    await asyncio.wait_for(stalled[name].wait(), 15)
                    start = time.monotonic()
                    await ws.send(json.dumps({"type": "cancel", "reason": "timeout"}))
                    answer = await asyncio.wait_for(running, 10)
                    self.assertLess(time.monotonic() - start, 10)
                    self.assertIn(name + " (", answer)
                    self.assertEqual(container.frames[-1], "done")
                    self.assertEqual((Path(folder) / name).read_text(), name)
        async with HTTPPeer(model) as proxy, production(proxy.url) as url:
            await asyncio.gather(*(check(url, n) for n in stalled))

    async def test_soft_deadline_with_stalled_model(self):
        arrived = asyncio.Event()

        async def model(*args):
            arrived.set()
            await asyncio.Future()

        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            async with HTTPPeer(model) as proxy, production(proxy.url) as url, connect(url, proxy=None) as ws:
                container = TaskContainer(folder)
                final = await asyncio.wait_for(container.consume(ws, task("Deliver memo.txt", seconds=3)), 4)
                self.assertTrue(arrived.is_set())
                self.assertIn("No deliverable", final)

    async def test_chunked_write_roundtrip(self):
        payload = bytes(range(251)) * 41500
        async def upload(session):
            size = await session.write_file("result.bin", payload)
            return f"{size} bytes"

        async def accept(ws):
            await taskbridge._session(ws, upload)

        with tempfile.TemporaryDirectory(dir=ROOT / "tests") as folder:
            container = TaskContainer(folder)
            async with serve(accept, "127.0.0.1", 0, max_size=taskbridge.MAX_FRAME, ping_interval=None) as server:
                port = server.sockets[0].getsockname()[1]
                async with connect(f"ws://127.0.0.1:{port}", proxy=None, max_size=taskbridge.MAX_FRAME) as ws:
                    request = task("Transfer")
                    request["limits"]["max_write_bytes"] = 3100000
                    answer = await container.consume(ws, request)
            self.assertEqual(answer, f"{len(payload)} bytes")
            self.assertEqual(Path(folder, "result.bin").read_bytes(), payload)
            self.assertEqual([a for _, a in container.chunks], [False, True, True, True])
            self.assertLessEqual(max(n for n, _ in container.chunks), 3100000)


if __name__ == "__main__":
    unittest.main()
