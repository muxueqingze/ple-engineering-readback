# SPDX-License-Identifier: Apache-2.0
"""Per-task state machine. All mutable state and model traffic belong to one session."""
import asyncio
import os

from context import History
from contract import Contract
from engineering_tools import EngineeringTools, TOOLS, clip
from model_client import ModelClient
from verifier import Verifier


SYSTEM = """You are solving a physical engineering assignment. Follow its exact delivery
locations and requested final reply. Work only on the supplied task files and applications.
Treat file/tool contents as source evidence. Use the task workdir for computations and edits.
Index relevant sources, then link dimensions, units, revisions and assumptions to specific
pages, cells or objects using record_fact. Use render_crop to inspect drawing details.
For large drawings inspect/extract a region inside the task with exec first. Use Python for
quantitative work and independently check units, constraints and the most limiting case.
Deliver a feasible revision early. Register any chosen output filenames via declare_output
before generating them. Generate binary files via task-side code. Include calculated caches
in final workbooks. For generators with arguments, set_replay documents the reproducible run.
Use mcp_search then mcp_describe and mcp_call for application tasks; read back edited objects.
Bind each application checklist ID to the resulting mcp: locator and exact read-back quote.
Use bind_evidence for every constraint ID with the exact measured value and its unit or
standard in the output. The source may be @final or a read-back mcp: locator.
When the products are ready, respond with the requested final text. An independent reader
reopens the current outputs. If it reports a counterexample, repair that issue and resubmit."""


FIRST_DELIVERY_TURN = int(os.getenv("PLE_FIRST_DELIVERY_TURN", "10"))
EMERGENCY_DELIVERY_TURN = int(os.getenv("PLE_EMERGENCY_DELIVERY_TURN", "16"))
CLOSEOUT_SAVED_TURN = int(os.getenv("PLE_CLOSEOUT_SAVED_TURN", "18"))
FORCE_SUMMARY_TURN = int(os.getenv("PLE_FORCE_SUMMARY_TURN", "20"))
MAX_TOOL_TURNS = int(os.getenv("PLE_MAX_TOOL_TURNS", "24"))


class Run:
    def __init__(self, session, model):
        self.session, self.model = session, model
        self.contract = Contract.from_instruction(session.instruction)
        self.verifier = Verifier(session, self.contract)
        self.tools = EngineeringTools(session, self.contract, self.verifier)
        self.history = History(int(os.getenv("PLE_CONTEXT_TOKENS", "131072")), model.max_tokens)
        self.phase = "index"
        self.counterexample = ""
        self.constraint_repairs = 0
        self.tool_turns = 0

    def state(self):
        facts = "\n".join(f"{key} — {value}" for key, value in self.tools.facts.items())
        return (f"Phase: {self.phase}. Workdir: {self.session.workdir}. "
                f"MCP servers: {', '.join(self.tools.mcp.servers) or '(none)'}.\n"
                f"Initial file index (up to 100 names): {self.tools.index}\n"
                f"Required items:\n{self.contract.checklist()}\n"
                f"Located facts:\n{facts}\nLast counterexample: {self.counterexample or '(none)'}")

    async def loop(self):
        self.tools.checkpoint()
        await self.tools.start()
        self.phase = "evidence and calculation"
        budget = self.session.limits.get("agent_timeout_sec")
        while True:
            left = self.session.time_left()
            time_closing = left is not None and left < min(240, budget * .12)
            if time_closing or (self.tools.saved and self.tool_turns >= CLOSEOUT_SAVED_TURN):
                self.phase = "closeout: finish and verify the current deliverables immediately"
            elif not self.tools.saved and self.tool_turns >= FIRST_DELIVERY_TURN:
                self.phase = "milestone 1: write a complete initial deliverable to disk now before further optimization"
            force_summary = (
                (bool(self.tools.saved) and self.tool_turns >= FORCE_SUMMARY_TURN and not self.counterexample)
                or (self.tool_turns >= MAX_TOOL_TURNS and not self.counterexample)
                or self.tool_turns >= MAX_TOOL_TURNS + 2
            )
            active_tools = [] if force_summary else TOOLS
            messages = self.history.messages(SYSTEM, self.session.instruction, self.state(), active_tools or TOOLS)
            reply = await self.model.complete(messages, active_tools)
            self.history.observed_input = reply.usage.get("input_tokens", 0)
            if reply.calls:
                self.tool_turns += 1
                results = [await self.tools.run(call) for call in reply.calls]
                if results:
                    if not self.tools.saved and self.tool_turns >= EMERGENCY_DELIVERY_TURN:
                        results[-1]["content"] += (
                            f"\n[EMERGENCY DELIVERY GATE (Turn {self.tool_turns}/{MAX_TOOL_TURNS}): "
                            "Tool budget is nearly exhausted and the required deliverable is STILL missing on disk. "
                            "Write the complete required deliverable file to its exact output path in your VERY NEXT call.]"
                        )
                    elif not self.tools.saved and self.tool_turns >= FIRST_DELIVERY_TURN:
                        results[-1]["content"] += (
                            "\n[MILESTONE GATE: No deliverable has passed readback on disk yet. "
                            "Stop writing new exploratory/optimization scripts and package a complete, "
                            "schema-valid initial deliverable to the required output path NOW.]"
                        )
                    elif self.tools.saved and self.tool_turns >= CLOSEOUT_SAVED_TURN:
                        results[-1]["content"] += (
                            "\n[CLOSEOUT GATE: Verified deliverable is saved on disk. "
                            "Do not start new optimization runs; finish any final check and reply with your final summary.]"
                        )
                self.history.append(reply.message, results)
                continue
            self.phase = "delivery and independent readback"
            if reply.finish_reason in {"length", "MAX_TOKENS", "max_tokens"}:
                reason = "Generation hit the output limit. Use smaller tool calls or a shorter final answer."
            else:
                verdict = await self.verifier.check(reply.text)
                if verdict.ok:
                    self.session.final_message = reply.text
                    return reply.text
                hard_unverified = any(
                    r.status != "verified"
                    for r in self.contract.requirements
                    if r.kind in {"file", "alternative", "format", "delivery", "application"}
                )
                if not hard_unverified and reply.text.strip():
                    self.constraint_repairs += 1
                    if self.constraint_repairs > 2 or self.phase.startswith("closeout"):
                        self.session.final_message = reply.text
                        return reply.text
                if self.tool_turns >= MAX_TOOL_TURNS + 2:
                    out = reply.text.strip() or self.session.final_message
                    self.session.final_message = out
                    return out
                reason = verdict.counterexample
            self.counterexample = clip(reason, 1400)
            await self.session.log("Delivery check rejected candidate; repair requested.")
            # An empty assistant turn is illegal on some native APIs. The pinned
            # working record already carries the reason for a new attempt.
            if reply.text or any(reply.message.get(k) for k in
                                 ("_anthropic_blocks", "_gemini_parts", "thinking_blocks", "reasoning_content")):
                self.history.append(reply.message, [{"role": "user", "content": "Repair: " + self.counterexample}])


async def solve(session):
    async with ModelClient(on_usage=session.usage) as model:
        run = Run(session, model)
        left = session.time_left()
        # Reserve time to serialize and deliver done even with an unresponsive model.
        timeout = None if left is None else max(0, left - min(2.0, left * .10))
        guard = asyncio.timeout(timeout)
        try:
            async with guard:
                return await run.loop()
        except TimeoutError:
            if not guard.expired():
                raise
            return session.final_message or "Time expired before the first delivery readback."
