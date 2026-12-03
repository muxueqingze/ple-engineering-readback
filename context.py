# SPDX-License-Identifier: Apache-2.0
"""Compact whole assistant/tool turns; native signed blocks stay byte-for-byte intact."""
import json


class ContextBudgetError(ValueError):
    pass


def estimate(message):
    # Images are encoded as vision inputs at dispatch, not tokenized as base64.
    if "_gemini_parts" in message:
        body = message["_gemini_parts"]
    elif "_anthropic_blocks" in message:
        body = message["_anthropic_blocks"]
    else:
        body = {k: v for k, v in message.items() if k != "images"}
    return 8 + len(json.dumps(body, ensure_ascii=False).encode()) // 3 + 1600 * len(message.get("images", []))


def locator(call):
    func = call["function"]
    try:
        args = json.loads(func["arguments"])
    except (TypeError, ValueError):
        args = {}
    keys = ("path", "page", "bbox", "server", "name", "locator", "requirement_id")
    fields = [f"{key}={str(args[key])[:180]}" for key in keys if isinstance(args, dict) and key in args]
    return " ".join([func["name"], *fields])


def shorten(result, location, available):
    """Keep the largest head and tail that fit the actual serialized size."""
    original = result["content"]
    marker = f"\n[Excerpt of {location}; reopen the source for omitted content.]\n"
    def excerpt(n):
        tail = n // 3
        return {**result, "content": original[:n-tail] + marker + (original[-tail:] if tail else "")}
    smallest = excerpt(0)
    if estimate(smallest) >= estimate(result):
        return result
    low, high = 0, len(original)
    while low < high:
        mid = (low + high + 1) // 2
        if estimate(excerpt(mid)) <= available:
            low = mid
        else:
            high = mid - 1
    return excerpt(low)


def fit_latest(group, target, hard):
    """Shrink readbacks first. Keep an unsplittable signed turn whole or omit it whole."""
    group = list(group)
    calls = {call["id"]: locator(call) for call in group[0].get("tool_calls", [])}
    indices = [i for i, msg in enumerate(group) if msg["role"] == "tool"]
    total = sum(map(estimate, group))
    for i in sorted(indices, key=lambda i: len(group[i]["content"]), reverse=True):
        if total <= target:
            break
        result = group[i]
        before = estimate(result)
        group[i] = shorten(result, calls.get(result["tool_call_id"], result["name"]), target-total+before)
        total += estimate(group[i]) - before
    # A fresh image must reach the model when it fits the physical window.
    # If a multi-image result exceeds even that window, ask for a smaller view.
    for i in reversed(indices):
        if total <= hard:
            break
        result = group[i]
        if result.get("images"):
            before = estimate(result)
            group[i] = {**result, "images": [], "content": result["content"] +
                        "\n[View exceeds remaining context; request a smaller crop.]"}
            total += estimate(group[i]) - before
    if total <= hard:
        return group
    notes = "; ".join(calls.values()) or "See the current working record."
    note = {"role": "user", "content": "A completed turn exceeded the context window. "
            "Reopen these sources before relying on them: " + notes[:1200]}
    # If the fixed prompt takes the entire budget it already carries the working record.
    return [note] if estimate(note) <= hard else []


class History:
    def __init__(self, window, output_reserve):
        self.hard_limit = window - output_reserve
        self.limit = int(0.70 * self.hard_limit)
        if self.limit < 256:
            raise ValueError("context window too small for output reserve")
        self.groups = []
        self.observed_input = 0
        self.compactions = 0

    def append(self, assistant, results):
        self.groups.append([assistant, *results])

    def messages(self, system, instruction, state, tools):
        prefix = [{"role": "system", "content": system},
                  {"role": "user", "content": instruction + "\n\nCurrent working record:\n" + state}]
        fixed = sum(map(estimate, prefix)) + estimate({"tools": tools})
        if fixed > self.hard_limit:
            raise ContextBudgetError(f"Instruction, working record and tools require about {fixed} input tokens; "
                                     f"available after output reserve: {self.hard_limit}")
        sizes = [sum(map(estimate, group)) for group in self.groups]
        total = fixed + sum(sizes)
        if max(total, self.observed_input) >= self.limit and sizes:
            # Reclaim headroom even when provider tokenization exceeded the estimate.
            keep_from = len(sizes) - 1
            kept = fixed + sizes[-1]
            while keep_from > 0 and kept + sizes[keep_from - 1] < self.limit * .72:
                keep_from -= 1
                kept += sizes[keep_from]
            if len(sizes) > 1:
                keep_from = max(1, keep_from)
            del self.groups[:keep_from]
            changed = bool(keep_from)
            if sizes[-1] + fixed > self.limit:
                fitted = fit_latest(self.groups[-1], self.limit-fixed, self.hard_limit-fixed)
                changed = changed or fitted != self.groups[-1]
                self.groups[-1:] = [fitted] if fitted else []
            self.compactions += int(changed)
            self.observed_input = 0
        return prefix + [message for group in self.groups for message in group]
