# SPDX-License-Identifier: Apache-2.0
"""Independently open the latest task-side files before acknowledging delivery."""

from __future__ import annotations

import inspect
import json
import re
import shlex
from dataclasses import dataclass
from pathlib import PurePosixPath


def _task_probe(spec):
    # This function is also executed inside the task container. Standard library only.
    import hashlib
    import json
    import os
    import shutil
    import subprocess
    import sys
    import tempfile
    import time
    import zipfile
    from pathlib import Path
    from xml.etree import ElementTree as ET

    def summation(path):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest()

    def inspect_sheet(container, member):
        import re
        # Remove Excel string literals so e.g. IFERROR(expr,"#REF!") is valid.
        errors = re.compile(r"#(?:REF!|DIV/0!|NAME\?|VALUE!|NUM!|NULL!|N/A\b)", re.I)
        with container.open(member) as stream:
            for _, elem in ET.iterparse(stream, events=("end",)):
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag == "c":
                    ref = member + "!" + elem.get("r", "?")
                    formula = elem.find("{*}f")
                    cached = elem.findtext("{*}v")
                    expression = re.sub(r'"(?:[^"]|"")*"', "", formula.text or "") if formula is not None else ""
                    error = errors.search(expression) or errors.fullmatch(cached or "")
                    if error or elem.get("t") == "e":
                        raise ValueError(f"{ref}: {error.group() if error else cached}")
                    if formula is not None and cached in (None, "") and elem.get("t") != "str":
                        raise ValueError(f"{ref}: formula has no calculated cache")
                    elem.clear()
                elif tag == "row":
                    elem.clear()

    def archive(path, suffix=None):
        suffix = suffix or path.suffix.lower()
        with zipfile.ZipFile(path) as container:
            members = [m for m in container.infolist() if not m.is_dir()]
            if not members:
                raise ValueError("archive contains no files")
            corrupt = container.testzip()
            if corrupt:
                raise ValueError(f"{corrupt}: unreadable CRC")
            if suffix == ".zip":
                for member in members:
                    extension = Path(member.filename).suffix.lower()
                    if extension in (".xlsx", ".xlsm"):
                        with container.open(member) as nested:
                            try:
                                archive(nested, extension)
                            except (ValueError, KeyError, ET.ParseError, zipfile.BadZipFile) as exc:
                                raise ValueError(f"{member.filename}: {exc}") from exc
            if suffix in (".xlsx", ".xlsm"):
                # Resolve workbook -> sheets through the package relationships;
                # a random ZIP with an xl/worksheets filename isn't a workbook.
                import posixpath
                types = ET.fromstring(container.read("[Content_Types].xml"))
                content_types = {item.get("PartName"): item.get("ContentType", "") for item in types}
                package = ET.fromstring(container.read("_rels/.rels"))
                main = next((item.get("Target", "").lstrip("/") for item in package
                             if item.get("Type", "").endswith("/officeDocument")), "")
                mime = content_types.get("/" + main, "").lower()
                if not main or not any(kind in mime for kind in ("spreadsheetml.sheet.main", "ms-excel.sheet.macroenabled.main")):
                    raise ValueError("package has no spreadsheet workbook main part")
                book = ET.fromstring(container.read(main))
                folder, basename = posixpath.split(main)
                rels = posixpath.join(folder, "_rels", basename + ".rels")
                links = ET.fromstring(container.read(rels))
                relations = {e.get("Id"): e for e in links}
                sheets = book.findall("{*}sheets/{*}sheet")
                if not sheets:
                    raise ValueError("workbook has no sheets")
                for sheet in sheets:
                    rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), "")
                    relation = relations[rid]
                    target = relation.attrib["Target"]
                    name = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(folder, target))
                    if relation.get("Type", "").endswith("/worksheet"):
                        inspect_sheet(container, name)
                    else:
                        container.getinfo(name)
            return f"{len(members)} readable archive members"

    def replay(path, recipe):
        base = Path.cwd().resolve()
        path = path.resolve()
        if not path.is_relative_to(base):
            raise ValueError("generator must be in the task working directory for replay")
        # Replay is for relocatable engineering programs. The cwd and inputs
        # are copies. The hook diagnoses accidental writes to original paths.
        write_guard = """
import os, sys
from pathlib import Path
root = Path.cwd().resolve()
original_root = os.environ['PLE_REPLAY_ORIGINAL']
def audit(event, args):
    if event == 'open':
        path, mode, flags = args
        paths = [path] if flags & (os.O_CREAT | os.O_RDWR | os.O_WRONLY | os.O_TRUNC) else []
    elif event in {'os.remove','os.rmdir','os.mkdir','os.chmod','os.truncate','os.utime'}:
        paths = args[:1]
    elif event in {'os.rename','os.link','os.symlink'}:
        paths = args[:2]
    elif event == 'subprocess.Popen':
        executable, argv, cwd, env = args
        if cwd and not Path(cwd).resolve().is_relative_to(root):
            raise PermissionError('use replay-relative child cwd')
        tokens = argv if isinstance(argv, (list,tuple)) else [argv]
        if any(original_root in os.fsdecode(t) for t in tokens):
            raise PermissionError('pass replay-relative paths to child commands')
        return
    elif event == 'os.system':
        if original_root in os.fsdecode(args[0]):
            raise PermissionError('pass replay-relative paths to shell commands')
        return
    else:
        return
    for path in paths:
        if not isinstance(path, int) and not Path(os.fsdecode(path)).resolve().is_relative_to(root):
            raise PermissionError('replay writes outside its temporary workspace')
sys.addaudithook(audit)
"""
        excluded = {Path(p).resolve() for p in spec["paths"]} - {path}
        for output in recipe.get("outputs", []):
            candidate = Path(output)
            if candidate.is_absolute() or ".." in candidate.parts:
                raise ValueError("replay output names must be relative to the task working directory")
            excluded.add((base / candidate).resolve())
        with tempfile.TemporaryDirectory(prefix="ple-replay-") as directory:
            root = Path(directory).resolve()
            rel = path.relative_to(base)
            # Copy inputs, including symlinked regular files, without exposing
            # writable links to originals or carrying old output into the run.
            for current, folders, files in os.walk(base):
                source = Path(current)
                folders[:] = [n for n in folders if n not in {".git", "__pycache__"}
                              and not (source / n).is_symlink() and (source / n).resolve() != root]
                target = root / source.relative_to(base)
                target.mkdir(parents=True, exist_ok=True)
                for filename in files:
                    original = source / filename
                    if original.resolve() in excluded or not original.is_file():
                        continue
                    dest = target / filename
                    shutil.copy2(original, dest)
            originals = {p.relative_to(root): (p.stat().st_size, p.stat().st_mtime_ns)
                         for p in root.rglob("*") if p.is_file()}
            wrapper = write_guard + """
import runpy, sys
from pathlib import Path
script = Path(sys.argv[1]).absolute()
sys.argv = sys.argv[1:]
sys.path[0] = str(script.parent)
runpy.run_path(str(script), run_name='__main__')
"""
            env = {**os.environ, "HOME": str(root), "TMPDIR": str(root), "TEMP": str(root),
                   "TMP": str(root), "PYTHONDONTWRITEBYTECODE": "1", "PLE_REPLAY_ORIGINAL": str(base)}
            argv = []
            for value in recipe.get("argv", []):
                option, separator, arg = value.partition("=") if value.startswith("--") and "=" in value else ("", "", value)
                candidate = Path(arg)
                if candidate.is_absolute() and candidate.is_relative_to(base):
                    arg = str(root / candidate.relative_to(base))
                argv.append(option + separator + arg)
            with tempfile.TemporaryFile() as log:
                proc = subprocess.run([sys.executable, "-B", "-c", wrapper, str(rel), *argv],
                                      cwd=root, env=env, stdout=log, stderr=log, timeout=60)
                if proc.returncode:
                    log.seek(max(0, log.tell() - 500))
                    raise ValueError("generator replay failed: " + log.read().decode(errors="replace").strip())
            requested = recipe.get("outputs", [])
            candidates = [root / n for n in requested] if requested else [
                p for p in root.rglob("*") if p.is_file() and not p.is_symlink() and
                originals.get(p.relative_to(root)) != (p.stat().st_size, p.stat().st_mtime_ns)]
            if not candidates:
                raise ValueError("generator exited successfully but produced no fresh file")
            siblings = {Path(name).resolve() for name in spec["paths"] if Path(name).suffix.lower() != ".py"}
            produced = {(base / p.relative_to(root)).resolve() for p in candidates}
            if siblings and not requested and not siblings.intersection(produced):
                raise ValueError("generator reproduced none of the declared artifacts; set_replay must name its expected output")
            if not requested and all(p.suffix.lower() in {".log", ".pyc"} for p in candidates):
                raise ValueError("generator produced only diagnostic files; name the engineering output with set_replay")
            for p in candidates:
                if not p.is_file() or p.stat().st_size == 0 or p.is_symlink():
                    raise ValueError(f"generator failed to reproduce {p.relative_to(root)}")
                if p.suffix.lower() in (".zip", ".xlsx", ".xlsm"):
                    archive(p)
                final = base / p.relative_to(root)
                if final.resolve() in excluded and final.is_file():
                    if zipfile.is_zipfile(final) and zipfile.is_zipfile(p):
                        def signature(package):
                            with zipfile.ZipFile(package) as zf:
                                return sorted((m.filename, m.file_size, m.CRC) for m in zf.infolist())
                        same = signature(final) == signature(p)
                    else:
                        same = summation(final) == summation(p)
                    if not same:
                        raise ValueError(f"regenerated {p.relative_to(root)} differs from the delivered file")
            listing = ", ".join(str(p.relative_to(root)) for p in candidates[:5])
            return f"generator reproduced {listing}"

    def search_file(path, needle):
        if path.suffix.lower() in (".docx", ".pptx", ".xlsx", ".xlsm"):
            with zipfile.ZipFile(path) as container:
                strings = []
                if "xl/sharedStrings.xml" in container.namelist():
                    with container.open("xl/sharedStrings.xml") as table:
                        for _, item in ET.iterparse(table, events=("end",)):
                            if item.tag.rsplit("}", 1)[-1] == "si":
                                strings.append("".join(item.itertext()))
                                item.clear()
                members = [m for m in container.namelist() if m.endswith(".xml") and
                           (m.startswith(("xl/worksheets/", "ppt/slides/slide")) or m == "word/document.xml")]
                for member in members:
                    row = []
                    with container.open(member) as stream:
                        for _, elem in ET.iterparse(stream, events=("end",)):
                            tag = elem.tag.rsplit("}", 1)[-1]
                            if tag == "c":
                                value = elem.findtext("{*}v", "")
                                if elem.get("t") == "s":
                                    value = strings[int(value)]
                                elif elem.get("t") == "inlineStr":
                                    value = "".join(elem.itertext())
                                if needle in value or needle in (elem.get("r", "") + "=" + value):
                                    return True
                                row.append(value)
                                elem.clear()
                            elif tag == "row":
                                if needle in " ".join(row):
                                    return True
                                row.clear()
                                elem.clear()
                            elif tag == "p":
                                if needle in "".join(elem.itertext()):
                                    return True
                                elem.clear()
            return False
        key = needle.encode()
        overlap = b""
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 18), b""):
                data = overlap + chunk
                if key in data:
                    return True
                overlap = data[-max(0, len(key) - 1):] if len(key) > 1 else b""
        return False

    if spec["action"] == "baseline":
        return {"started": time.time_ns(), "existing": {
            name: summation(Path(name)) for name in spec["paths"] if Path(name).is_file()}}
    results = {}
    for name in spec["select"]:
        path = Path(name)
        try:
            if not path.is_file():
                raise FileNotFoundError("missing file")
            stat = path.stat()
            if not stat.st_size:
                raise ValueError("empty file")
            signature = [stat.st_size, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_ino]
            if spec["action"] == "inspect" and spec.get("previous", {}).get(name) == signature:
                results[name] = {"unchanged": True}
                continue
            before_task = max(stat.st_ctime_ns, stat.st_mtime_ns) < spec["started"]
            if (name in spec["existing"] and spec["existing"][name] == summation(path)) or (name not in spec["initial_paths"] and before_task):
                raise ValueError("stale: no content change since task start")
            detail = f"{stat.st_size} bytes"
            with path.open("rb") as stream:
                if not stream.read(1):
                    raise ValueError("empty on readback")
            if path.suffix.lower() in (".zip", ".xlsx", ".xlsm"):
                detail += ", " + archive(path)
            if path.suffix.lower() == ".py" and spec["action"] == "verify":
                detail += ", " + replay(path, spec["replay"].get(name, {}))
            keys = spec["quotes"].get(name, [])
            hits = [quote for quote in keys if search_file(path, quote)]
            if path.stat().st_mtime_ns != stat.st_mtime_ns or path.stat().st_size != stat.st_size:
                raise ValueError("changed while verifier was reading")
            results[name] = {"ok": True, "detail": detail, "quotes": hits, "signature": signature}
        except (OSError, ValueError, KeyError, IndexError, RuntimeError, ET.ParseError, zipfile.BadZipFile,
                subprocess.TimeoutExpired) as exc:
            results[name] = {"ok": False, "detail": str(exc)[:700]}
    return results


_PROGRAM = inspect.getsource(_task_probe) + "\nimport sys,json\nprint(json.dumps(_task_probe(json.loads(sys.argv[1]))))"


@dataclass
class Verdict:
    ok: bool
    counterexample: str
    verified_paths: list[str]


class Verifier:
    def __init__(self, session, contract):
        self.session, self.contract = session, contract
        self.started = None
        self.existing = {}
        self.initial_paths = []
        self.recipes = {}
        self.inspected = {}
        self.mcp = {}
        self.mcp_writes = {}

    def record_mcp_write(self, server, action, arguments, content):
        """Keep addressable values from actual write receipts to match subsequent reads."""
        def keys(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key.casefold() in {"id", "subject", "title", "object_id", "message_id", "document_id", "ticket_id"}:
                        if isinstance(item, (str, int)) and str(item).strip():
                            yield str(item).casefold()
                    else:
                        yield from keys(item)
            elif isinstance(value, list):
                for item in value:
                    yield from keys(item)
        try:
            receipt = json.loads(content)
        except (TypeError, ValueError):
            receipt = {}
        markers = set(keys(receipt)) | set(keys(arguments))
        self.mcp_writes.setdefault(server, []).append((action, markers))

    def record_mcp(self, locator, text):
        if not locator.startswith("mcp:"):
            raise ValueError("Use an mcp: locator for task application evidence")
        self.mcp[locator] = text

    def invalidate_mcp(self, server=None):
        if server is None:
            self.mcp.clear()
        else:
            self.mcp = {key: text for key, text in self.mcp.items() if not key.startswith(f"mcp:{server}/")}

    async def _run(self, payload):
        command = shlex.join(["python3", "-c", _PROGRAM, json.dumps(payload)])
        result = await self.session.exec(command, timeout_sec=100)
        if result["exit_code"] != 0 or result.get("truncated") or result.get("timed_out"):
            raise ValueError("task-side check incomplete: " + result.get("output", "")[-350:])
        try:
            return json.loads(result["output"])
        except ValueError as exc:
            raise ValueError("task-side check returned no readable verdict") from exc

    async def baseline(self):
        self.initial_paths = self.contract.paths
        state = await self._run({"action": "baseline", "paths": self.initial_paths})
        self.started, self.existing = state["started"], state["existing"]

    def set_replay(self, path, argv, outputs):
        if path not in self.contract.paths or PurePosixPath(path).suffix.lower() != ".py":
            raise ValueError("Register a declared .py deliverable")
        self.recipes[path] = {"argv": list(argv), "outputs": list(outputs)}
        return path

    async def _inspect(self, action, paths, previous=None):
        if self.started is None:
            raise ValueError("task baseline is missing")
        quotes = {}
        for row in self.contract.requirements:
            if row.needle and row.source in self.contract.paths:
                quotes.setdefault(row.source, []).append(row.needle)
        return await self._run(dict(action=action, select=paths, paths=self.contract.paths,
                                    started=self.started, initial_paths=self.initial_paths, existing=self.existing,
                                    quotes=quotes, replay=self.recipes, previous=previous or {}))

    async def inspect_many(self, paths):
        if not paths:
            return {}
        previous = {p: self.inspected[p]["signature"] for p in paths if p in self.inspected}
        results = await self._inspect("inspect", paths, previous)
        summaries = {}
        for p, item in results.items():
            if item.get("unchanged"):
                item = self.inspected[p]
            if item.get("ok"):
                self.inspected[p] = item
                summaries[p] = f"{p} ({item['detail']})"
            else:
                self.inspected.pop(p, None)
                summaries[p] = ""
        return summaries

    async def inspect(self, path):
        return (await self.inspect_many([path]))[path]

    async def check(self, final_message):
        if not final_message or not final_message.strip():
            return Verdict(False, "Final answer is empty; provide the requested answer and cite delivered work.", [])
        try:
            results = await self._inspect("verify", self.contract.paths) if self.contract.paths else {}
        except ValueError as exc:
            return Verdict(False, str(exc), [])
        verified = [p for p, result in results.items() if result["ok"]]
        failure = ""
        for row in self.contract.requirements:
            if row.kind in {"file", "alternative"}:
                selected = next((p for p in row.targets if p in verified), row.targets[0])
                item = results[selected]
                row.status, row.detail = ("verified" if item["ok"] else "failed"), f"{selected}: {item['detail']}"
            elif row.kind == "format":
                aliases = {"markdown": (".md",), "spreadsheet": (".xlsx", ".xlsm", ".csv", ".ods"),
                           "workbook": (".xlsx", ".xlsm", ".ods")}
                extensions = {ext for fmt in row.targets for ext in aliases.get(fmt, ("." + fmt,))}
                found = next((p for p in verified if PurePosixPath(p).suffix.lower() in extensions), "")
                row.status = "verified" if found else "missing_evidence"
                row.detail = found or "Declare and write an artifact in the requested format."
            elif row.kind == "delivery":
                row.status = "verified" if verified else "missing_evidence"
                row.detail = ", ".join(verified[:3]) or "Declare and write the requested artifact."
            elif row.kind == "application":
                # Read-only discovery cannot verify an operation that mutates an application.
                server = row.source.removeprefix("mcp:").split("/", 1)[0]
                record = self.mcp.get(row.source, "")
                haystack = (row.source + " " + record).casefold()
                matched = any(not markers or any(marker in haystack for marker in markers)
                              for action, markers in self.mcp_writes.get(server, []))
                ok = matched and bool(row.needle) and row.needle in record
                row.status = "verified" if ok else "missing_evidence"
                row.detail = row.source if ok else "Perform the application write, then bind its read-back locator and exact result."
            elif row.kind == "constraint":
                if row.source == "@final":
                    present = row.needle in final_message
                elif row.source.startswith("mcp:"):
                    present = row.needle in self.mcp.get(row.source, "")
                else:
                    present = row.needle in results.get(row.source, {}).get("quotes", [])
                present = present and bool(row.needle)
                if present:
                    row.status, row.detail = _constraint(row.targets[0], row.needle)
                    row.detail = row.source + ": " + row.detail
                else:
                    row.status, row.detail = "missing_evidence", "Bind a verifiable result with value/unit or standard in a delivered file or @final."
            if row.status != "verified" and not failure:
                failure = f"{row.id} {row.status} {', '.join(row.targets)}: {row.detail}"
        return Verdict(not failure, failure, verified)


def _constraint(target, quote):
    """Check a recorded comparison in like units, or an explicit standard/source citation."""
    bound = re.fullmatch(r"(<=|>=|[<>=≤≥]|at (?:least|most)|maximum|minimum|(?:not\s+)?exceed|below|above|under|within|less than|more than|(?:no|not) more than|(?:no|not) less than|不超过|至少|至多)\s*(?:of\s+)?([-+]?\d[\d,.]*)\s*(.*)", target, re.I)
    if bound:
        import operator
        op, limit, units = bound.groups()
        values = re.findall(r"(?<![\w.,])([-+]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*"
                            + re.escape(units) + r"(?![\w/])", quote, re.I)
        if len(values) != 1:
            return "missing_evidence", f"Quote one observed value in {units or 'the required units'}."
        relation = {"<": operator.lt, "below": operator.lt, "under": operator.lt, "less than": operator.lt,
                    ">": operator.gt, "exceed": operator.gt, "above": operator.gt, "more than": operator.gt, "=": operator.eq,
                    "at least": operator.ge, ">=": operator.ge, "≥": operator.ge, "minimum": operator.ge,
                    "no less than": operator.ge, "not less than": operator.ge, "至少": operator.ge}.get(op.lower(), operator.le)
        observed = float(values[0].replace(",", ""))
        ok = relation(observed, float(limit.replace(",", "").rstrip(".")))
        return ("verified" if ok else "failed"), f"observed {observed:g} {units}, required {target}"
    if "".join(target.casefold().split()) in "".join(quote.casefold().split()):
        return "verified", quote[:180]
    return "missing_evidence", f"Source must identify {target}."
