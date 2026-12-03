# SPDX-License-Identifier: Apache-2.0
import unittest

from context import ContextBudgetError, History, estimate


def turn(i, text, images=(), signature="opaque"):
    ident = str(i)
    call = {"id": ident, "type": "function", "function": {
        "name": "read_text", "arguments": '{"path":"drawing.txt"}'}}
    assistant = {"role": "assistant", "content": "", "tool_calls": [call],
                 "thinking_blocks": [{"type": "thinking", "signature": signature}]}
    return assistant, [{"role": "tool", "name": "read_text", "tool_call_id": ident,
                        "content": text, "images": list(images)}]


def size(messages):
    return sum(map(estimate, messages)) + estimate({"tools": []})


class ContextTests(unittest.TestCase):
    def test_single_oversized_result_keeps_signed_call_locator_and_excerpt(self):
        h = History(2048, 512)
        assistant, results = turn(1, "START" + "测" * 16000 + "END")
        h.append(assistant, results)
        msgs = h.messages("sys", "instruction", "latest failure at A1", [])
        self.assertEqual(msgs[-2], assistant)
        self.assertLessEqual(size(msgs), h.limit)
        self.assertEqual(h.compactions, 1)
        self.assertIn("latest failure at A1", msgs[1]["content"])
        self.assertEqual(msgs[-1]["tool_call_id"], "1")
        self.assertIn("drawing.txt", msgs[-1]["content"])
        self.assertTrue(msgs[-1]["content"].startswith("START"))
        self.assertTrue(msgs[-1]["content"].endswith("END"))

    def test_measured_limit_retires_old_pairs_atomically(self):
        h = History(4000, 1000)
        for i in range(4):
            h.append(*turn(i, "short"))
        h.observed_input = h.limit + 1
        msgs = h.messages("sys", "instruction", "record", [])
        self.assertLess(len(msgs), 10)
        for i in range(2, len(msgs), 2):
            self.assertEqual(msgs[i]["tool_calls"][0]["id"], msgs[i+1]["tool_call_id"])
            self.assertEqual(msgs[i]["thinking_blocks"][0]["signature"], "opaque")
        self.assertEqual(msgs[-1]["tool_call_id"], "3")

    def test_unsplittable_turn_and_required_prefix(self):
        h = History(2048, 512)
        h.append(*turn(1, "ok", signature="S"*9000))
        msgs = h.messages("sys", "instruction", "record", [])
        self.assertEqual([m["role"] for m in msgs], ["system", "user", "user"])
        self.assertIn("drawing.txt", msgs[-1]["content"])
        self.assertLessEqual(size(msgs), h.hard_limit)
        with self.assertRaisesRegex(ContextBudgetError, "available after output reserve"):
            h.messages("sys", "instruction", "y"*9000, [])

    def test_new_image_survives_soft_threshold_and_multiple_images_respect_hard_limit(self):
        image = {"mime_type": "image/jpeg", "data": "abc"}
        for images, should_keep in (([image], True), ([image, image], False)):
            with self.subTest(images=len(images)):
                h = History(3300, 1200)
                h.append(*turn(1, "Viewport", images=images))
                msgs = h.messages("sys", "instruction", "record", [])
                self.assertEqual(bool(msgs[-1]["images"]), should_keep)
                self.assertLessEqual(size(msgs), h.hard_limit)
