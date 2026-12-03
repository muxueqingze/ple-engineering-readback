# SPDX-License-Identifier: Apache-2.0
"""Build an addressable delivery checklist from the current instruction."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath


@dataclass
class Requirement:
    id: str
    kind: str
    quote: str
    targets: tuple[str, ...] = ()
    status: str = "pending"
    detail: str = ""
    source: str = ""
    needle: str = ""


_SUFFIX = r"(?:pdf|md|txt|csv|tsv|jsonl?|ya?ml|xml|html?|py|zip|xlsx?|xlsm|docx?|pptx?|ifc|dwg|dxf|step|stp|svg|png|jpe?g|webp|ods|odt|inp|geojson|ipynb|rvt|stl)"
_FILE = re.compile(
    rf"[`\x22]([^`\x22\n]*?[a-zA-Z0-9_-]\.{_SUFFIX})[`\x22]"
    rf"|(?<![\w.])((?:\.?\.?/|/)?(?:[\w.+-]+/)*[\w+-][\w.+-]*\.{_SUFFIX})(?!\w)", re.I)
_OUT = re.compile(r"\b(?:deliver(?:able)?s?|submi(?:t|ssions?)|outputs?|save|write|export|create|produce|update|edit|return|attach|place|provide|generate|populate|complete|fill|store|upload|package|named)\b|交付|提交|保存|输出|写入|生成|更新", re.I)
_IN = re.compile(r"\b(?:sources?|inputs?|references?|templates?|read|using|use|from|based on|consult|according to|described in|inspect|analy[sz]e)\b|输入|读取|参考|根据", re.I)
_FORMATS = re.compile(r"\b(pdf|xlsx|docx|csv|json|markdown|spreadsheet|workbook|zip|ifc|dxf|pptx)\b", re.I)
_STANDARD = re.compile(r"\b(?:ISO|IEC|IEEE|ASME|ASTM|ASHRAE|ASCE|NFPA|NEC|EN|DIN|ACI|AISC|IBC|BS|GB(?:/T)?)\s*[- ]?\d+[\w.:/-]*\b", re.I)
_NUMBER = re.compile(r"(?:<=|>=|[<>=≤≥±]|\bat (?:least|most)\b|\b(?:maximum|minimum|(?:not\s+)?exceed|below|above|under|within|less than|more than|(?:no|not) more than|(?:no|not) less than)\b|至少|至多|不超过)\s*(?:of\s+)?[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:\s*(?:%|[a-zA-Zµ°]+(?:/[a-zA-Z]+)?))?", re.I)
_MEASURE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:%|k?m[m²³]?|ft|inches|MPa|kPa|psi|kN|MW|kW|kV|°[CF]|kg|kWh|Hz|rpm)\b", re.I)
_APP = re.compile(r"\b(?:send|post|publish|schedule|update|create|edit)\b[^.!?\n]{0,72}\b(?:e-?mail|message|calendar event|appointment|ticket|issue|app record)\b|发送.{0,20}(?:邮件|消息)", re.I)


def _clauses(instruction):
    return [s.strip() for s in re.split(r"(?:\n+|(?<=[.!?。；;])\s+|[；。])", instruction) if s.strip()]


def _file_paths(text):
    for match in _FILE.finditer(text):
        path = (match.group(1) or match.group(2)).strip()
        if (not path.startswith(("http:", "https:"))
                and not any(c in path for c in "*?<>|")
                and not re.match(r"^(?:python3?|bash|sh|uv|pip|curl|git)\s", path, re.I)):
            yield match.start(), match.end(), str(PurePosixPath(path))


@dataclass
class Contract:
    instruction: str
    requirements: list[Requirement] = field(default_factory=list)

    @classmethod
    def from_instruction(cls, instruction: str):
        contract = cls(instruction)
        section = ""
        for clause in _clauses(instruction):
            paths = list(_file_paths(clause))
            if not paths and (clause.endswith((":","：")) or clause.startswith("#")):
                section = clause
            outputs = []
            for index, end, path in paths:
                prefix = clause[:index]
                cues = [(m.start(), "input") for m in _IN.finditer(prefix)]
                cues.extend((m.start(), "output") for m in _OUT.finditer(prefix))
                # "Using X, write Y" and "write Y from X" assign different roles.
                direction = max(cues)[1] if cues else ""
                if not direction and re.search(r"\b(?:is provided|contains the inputs?|is the template)\b", clause[index:], re.I):
                    direction = "input"
                has_submission_zip = any(p.lower().endswith("submission.zip") for p in contract.paths)
                if has_submission_zip and not path.lower().endswith(".zip"):
                    continue
                if re.search(r"\b(?:optional|may write)\b", clause, re.I):
                    continue
                if not direction:
                    has_zip = any(p.lower().endswith(".zip") for p in contract.paths)
                    direction = "input" if _IN.search(section) else ("output" if _OUT.search(section) and not has_zip else "")
                if direction == "output" or (not direction and _OUT.search(clause)):
                    outputs.append((index, end, path))
            groups = []
            for pos, (index, end, path) in enumerate(outputs):
                joins = clause[outputs[pos-1][1]:index] if pos else ""
                if pos and re.fullmatch(r"\s*,?\s*(?:or|或者|或)\s*", joins, re.I):
                    groups[-1].append(path)
                else:
                    groups.append([path])
            for group in groups:
                if len(group) > 1:
                    contract._add("alternative", clause, tuple(group))
                else:
                    contract.declare(group[0], clause)
            if _APP.search(clause):
                contract._add("application", clause, ())
            # A format-only output still needs a real declared artifact.
            formats = _FORMATS.findall(clause) if _OUT.search(clause) and not paths else []
            if formats and not clause.endswith((":","：")):
                choices = tuple(dict.fromkeys(x.lower() for x in formats))
                if re.search(r"\bor\b|或者|任选", clause, re.I):
                    contract._add("format", clause, choices)
                else:
                    for fmt in choices:
                        contract._add("format", clause, (fmt,))
            elif not paths and _OUT.search(clause) and re.search(r"\b(?:file|archive|attachment|directory)\b", clause, re.I):
                if not re.search(r"\b(?:no|not|when|if)\b|[:：]$", clause, re.I):
                    contract._add("delivery", clause, ())
            if not re.search(r"\bfails?\b|\bviolat|\bpenalt|\bheadless\b", clause, re.I):
                follows = list(_NUMBER.finditer(clause)) + list(_STANDARD.finditer(clause))
                for match in follows:
                    if sum(1 for r in contract.requirements if r.kind == "constraint") < 12:
                        contract._add("constraint", clause, (match.group().strip(),))
        return contract

    def _add(self, kind, quote, targets):
        row = Requirement(f"R{len(self.requirements) + 1}", kind, quote, targets)
        self.requirements.append(row)
        return row

    @property
    def paths(self):
        return list(dict.fromkeys(p for row in self.requirements
                    if row.kind in {"file", "alternative"} for p in row.targets))

    def declare(self, path, quote="Declared deliverable"):
        if not path.strip() or "\x00" in path:
            raise ValueError("A deliverable needs a nonempty path")
        path = str(PurePosixPath(path))
        for row in self.requirements:
            if row.kind in {"file", "alternative"} and path in row.targets:
                return row.id
            if row.kind == "file":
                existing = row.targets[0]
                if existing.endswith("/" + path):
                    return row.id
                if path.endswith("/" + existing):
                    row.targets = (path,)
                    return row.id
        return self._add("file", quote, (path,)).id

    def bind_evidence(self, requirement_id, path, needle):
        row = next((r for r in self.requirements if r.id == requirement_id), None)
        if row is None or row.kind not in {"constraint", "application"}:
            raise ValueError("Use a constraint or application ID from the checklist")
        if row.kind == "application" and not path.startswith("mcp:"):
            raise ValueError("Use the locator of a task application read-back")
        if path != "@final" and not path.startswith("mcp:") and str(PurePosixPath(path)) not in self.paths:
            raise ValueError("Evidence source must be a declared deliverable, MCP read locator or @final")
        if not needle.strip():
            raise ValueError("Quote the result with its value, unit or standard")
        row.source, row.needle = path, needle.strip()
        row.status, row.detail = "pending", ""
        return row.id

    def checklist(self):
        return "\n".join(f"{r.id} [{r.status}] {r.kind} {', '.join(r.targets)} | {r.quote}"
                         + (f" | {r.detail}" if r.detail else "") for r in self.requirements)
