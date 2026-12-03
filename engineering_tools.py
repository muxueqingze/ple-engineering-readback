# SPDX-License-Identifier: Apache-2.0
"""Small, fixed model-facing tool surface. Application schemas stay task-local."""
import asyncio
import base64
import json
import posixpath
import re
import shlex

from mcp_tools import MCPError, MCPTools
from taskbridge import TaskError
from vision import render_crop


def function(name, description, properties, required):
    parameters = {"type": "object", "properties": properties, "required": required}
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


S = {"type": "string"}
I = {"type": "integer"}
STRINGS = {"type": "array", "items": S}
TOOLS = [
    function("exec", "Run bash inside the task workdir for inspection, engineering calculations and generation. Return exit status and output.", {"command": S, "timeout_sec": I}, ["command"]),
    function("read_text", "Read UTF-8 text; offset and limit are characters. Use exec for large files or binary extraction.", {"path": S, "offset": I, "limit": I}, ["path"]),
    function("write_file", "Write UTF-8 text to the task filesystem. Use exec to generate binary artifacts.", {"path": S, "text": S}, ["path", "text"]),
    function("render_crop", "View a task image or PDF page. bbox=[left,top,right,bottom] in pixels or PDF points from top left. page starts at 1.", {"path": S, "page": I, "dpi": I, "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4}}, ["path"]),
    function("record_fact", "Remember a measurement, units, revision or calculation and its precise source (page/cell/object).", {"locator": S, "fact": S}, ["locator", "fact"]),
    function("declare_output", "Register an additional final path when the instruction leaves its name open. Register before writing it.", {"path": S}, ["path"]),
    function("bind_evidence", "Bind a numerical, standard or application checklist ID to an exact quote in a declared output, @final, or an observed mcp: locator.", {"requirement_id": S, "path": S, "needle": S}, ["requirement_id", "path", "needle"]),
    function("set_replay", "Specify arguments and expected fresh output names for an independently rerun Python generator. Use relative paths.", {"path": S, "argv": STRINGS, "outputs": STRINGS}, ["path", "argv", "outputs"]),
    function("mcp_search", "Search task application actions by name or description. Empty query browses. Results contain names only with short descriptions.", {"query": S, "limit": I, "offset": I}, ["query"]),
    function("mcp_describe", "Expand the exact input schema for one application action.", {"server": S, "name": S}, ["server", "name"]),
    function("mcp_call", "Call a selected application action with its schema's arguments. Reopen changed application objects with a read tool.", {"server": S, "name": S, "arguments": {"type": "object"}}, ["server", "name", "arguments"]),
]


INDEX = """import json,os
from pathlib import Path
p=Path.cwd()
rows=[]
for root,dirs,files in os.walk(p):
    dirs[:]=sorted(d for d in dirs if not d.startswith('.'))
    for name in sorted(files):
        f=Path(root)/name
        rows.append(str(f.relative_to(p)))
        if len(rows)>=100: break
    if len(rows)>=100: break
print(json.dumps(rows))"""


def clip(text, limit):
    if len(text) <= limit:
        return text
    return text[:limit * 3 // 4] + "\n[excerpt; retrieve the source for more]\n" + text[-limit // 4:]


def application_operation(name, annotations):
    """Unclassified application actions can invalidate evidence, never certify a write."""
    words = set(re.findall(r"[a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1_\2", name).lower()))
    if annotations.get("readOnlyHint") is True:
        return "read"
    writes = {"send", "post", "publish", "schedule", "write", "create", "update", "insert", "edit",
              "append", "set", "move", "delete", "remove", "submit", "attach", "save", "add", "patch"}
    if words & writes:
        return "write"
    if annotations.get("readOnlyHint") is not False and words & {"read", "get", "list", "search", "fetch", "find", "view", "open", "query"}:
        return "read"
    return "unknown"


class EngineeringTools:
    def __init__(self, session, contract, verifier):
        self.session, self.contract, self.verifier = session, contract, verifier
        self.mcp = MCPTools(session)
        self.facts = {}
        self.saved = {}
        self.index = ""

    async def start(self):
        await self.verifier.baseline()
        listing = await self.session.exec(shlex.join(["python3", "-c", INDEX]))
        if listing["exit_code"] or listing.get("truncated"):
            self.index = "Index incomplete; use exec to inspect the task workspace."
        else:
            self.index = clip(listing["output"], 5000)

    def path_key(self, path):
        return posixpath.normpath(posixpath.join(self.session.workdir, path))

    def checkpoint(self):
        self.session.final_message = ("Last independently read in the task workspace: " +
            "; ".join(self.saved.values()) + ". Final verification incomplete." if self.saved else
            "No deliverable has passed file readback yet.")

    async def check_saved(self, paths):
        for path, item in (await self.verifier.inspect_many(paths)).items():
            if item:
                self.saved[path] = item
            else:
                self.saved.pop(path, None)
        self.checkpoint()

    async def dispatch(self, name, args):
        if name == "exec":
            reply = await self.session.exec(**args)
            # A command can produce a valid partial result even on a nonzero exit.
            await self.check_saved(self.contract.paths)
            return json.dumps(reply, ensure_ascii=False), []
        if name == "write_file":
            path = args["path"]
            size = await self.session.write_file(path, args["text"])
            await self.check_saved([p for p in self.contract.paths if self.path_key(p) == self.path_key(path)])
            return f"Wrote {size} bytes to {path}", []
        if name == "read_text":
            text = (await self.session.read_file(args["path"])).decode("utf-8")
            start = max(0, args.get("offset", 0))
            end = start + min(20000, max(1, args.get("limit", 10000)))
            return f"{args['path']} chars {start}:{min(end,len(text))} of {len(text)}\n" + text[start:end], []
        if name == "render_crop":
            raw = await self.session.read_file(args["path"])
            locator, image = await asyncio.to_thread(render_crop, raw, **args)
            self.facts.setdefault(locator, "Region viewed.")
            return locator, [image]
        if name == "record_fact":
            locator = args["locator"].strip()
            fact = args["fact"].strip()
            if not locator or not fact:
                raise ValueError("Both locator and fact must be nonempty")
            self.facts[locator] = fact
            return locator, []
        if name == "declare_output":
            return self.contract.declare(**args), []
        if name == "bind_evidence":
            return self.contract.bind_evidence(**args), []
        if name == "set_replay":
            return self.verifier.set_replay(**args), []
        if name == "mcp_search":
            return json.dumps(await self.mcp.search(**args), ensure_ascii=False), []
        if name == "mcp_describe":
            return json.dumps(await self.mcp.describe(**args), ensure_ascii=False), []
        if name == "mcp_call":
            server, action = args["server"], args["name"]
            desc = await self.mcp.describe(server, action)
            operation = application_operation(action, desc.get("annotations", {}))
            result = await self.mcp.call(**args)
            content = result.text
            if result.is_error:
                content = "Application error: " + content
            elif operation == "read":
                locator = f"mcp:{server}/{action} " + json.dumps(args["arguments"], sort_keys=True)
                self.verifier.record_mcp(locator, content)
                if server in self.verifier.mcp_writes:
                    self.saved[locator] = clip(locator + " returned " + content, 320)
                    self.checkpoint()
                content = locator + "\n" + content
            else:
                self.verifier.invalidate_mcp(server)
                # The checkpoint describes the last successful read, even while a
                # new revision is waiting to be re-opened. The final gate rechecks.
                if operation == "write":
                    self.verifier.record_mcp_write(server, action, args["arguments"], content)
            return content, [{"mime_type": mime, "data": base64.b64encode(raw).decode("ascii")}
                             for mime, raw in result.images]
        raise ValueError(f"Unknown tool {name!r}")

    async def run(self, call):
        func = call["function"]
        try:
            args = json.loads(func["arguments"])
            if not isinstance(args, dict):
                raise ValueError("Tool arguments must be a JSON object")
            text, images = await self.dispatch(func["name"], args)
        except (TaskError, MCPError, ValueError, KeyError, TypeError) as exc:
            text, images = f"Tool failed: {exc}", []
        return {"role": "tool", "tool_call_id": call["id"], "name": func["name"],
                "content": clip(text, 24000), "images": images}
