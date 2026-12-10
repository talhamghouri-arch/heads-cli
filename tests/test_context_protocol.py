"""Protocol parser and context compaction tests."""

from __future__ import annotations

import unittest

from heads.context import compact, estimate_history_tokens, keep_index, should_compact
from heads.protocol import PromptedStreamFilter, parse_prompted, prompted_protocol
from tests.helpers import ScriptedProvider, make_settings


class ProtocolTests(unittest.TestCase):
    def test_basic_call(self):
        parsed = parse_prompted('I will look.\n<tool_call>{"name":"read","arguments":{"path":"a.py"}}</tool_call>\nDone.')
        self.assertEqual(parsed.text, "I will look.\n\nDone.")
        self.assertEqual(len(parsed.calls), 1)
        self.assertEqual(parsed.calls[0].name, "read")
        self.assertEqual(parsed.calls[0].arguments, {"path": "a.py"})

    def test_multiple_calls_and_fence(self):
        text = (
            "Working.\n"
            "<tool_call>{\"name\":\"read\",\"arguments\":{\"path\":\"a\"}}</tool_call>\n"
            "```tool_call\n"
            '{"name": "grep", "arguments": {"pattern": "x"}}\n'
            "```\n"
        )
        parsed = parse_prompted(text)
        self.assertEqual([call.name for call in parsed.calls], ["read", "grep"])
        self.assertEqual(parsed.text, "Working.")

    def test_name_attribute(self):
        parsed = parse_prompted('<tool_call name="glob">{"pattern": "**/*.py"}</tool_call>')
        self.assertEqual(parsed.calls[0].name, "glob")
        self.assertEqual(parsed.calls[0].arguments["pattern"], "**/*.py")

    def test_invalid_json(self):
        parsed = parse_prompted('<tool_call>{"name": "read", "arguments": {"path": }}</tool_call>')
        self.assertEqual(len(parsed.calls), 1)
        self.assertIsNotNone(parsed.calls[0].parse_error)
        self.assertTrue(parsed.errors)

    def test_unterminated(self):
        parsed = parse_prompted("Before <tool_call>{\"name\": \"read\", \"arguments\": {}}")
        self.assertIn("Before", parsed.text)
        self.assertEqual(len(parsed.calls), 1)
        self.assertIn("unterminated", parsed.calls[0].parse_error or "")

    def test_json_string_arguments(self):
        parsed = parse_prompted('<tool_call>{"name":"read","arguments":"{\\"path\\":\\"a\\"}"}</tool_call>')
        self.assertEqual(parsed.calls[0].arguments, {"path": "a"})

    def test_prompt_includes_catalog(self):
        text = prompted_protocol(
            [
                {
                    "type": "function",
                    "function": {
                        "name": "read",
                        "description": "Read a file",
                        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
                    },
                }
            ]
        )
        self.assertIn("<tool_call>", text)
        self.assertIn("read(path: string)", text)

    def test_stream_filter_handles_split_markup(self):
        out: list[str] = []
        stream = PromptedStreamFilter(out.append)
        for chunk in ["Let me ", "check.\n<tool_", 'call>{"name":"read","arguments":{"path":"a"}}', "</tool_call>\nOkay."]:
            stream.feed(chunk)
        stream.finish()
        text = "".join(out)
        self.assertEqual(text, "Let me check.\n\nOkay.")

    def test_stream_filter_handles_fenced_call(self):
        out: list[str] = []
        stream = PromptedStreamFilter(out.append)
        stream.feed("Before\n```tool_call\n")
        stream.feed('{"name":"glob","arguments":{"pattern":"*.py"}}\n')
        stream.feed("```\nAfter")
        stream.finish()
        self.assertEqual("".join(out), "Before\n\nAfter")

    def test_stream_filter_emits_plain_text(self):
        out: list[str] = []
        stream = PromptedStreamFilter(out.append)
        stream.feed("No tool call here.\n")
        stream.finish()
        self.assertEqual("".join(out), "No tool call here.\n")


class ContextTests(unittest.TestCase):
    def test_estimates_grow(self):
        messages = [{"role": "user", "content": "x" * 400}]
        self.assertGreater(estimate_history_tokens(messages), 50)

    def test_should_compact(self):
        self.assertTrue(should_compact(900, "system", 1000, 0.8))
        self.assertFalse(should_compact(100, "system", 1000, 0.8))
        self.assertFalse(should_compact(900, "", 0, 0.8))

    def test_keep_index(self):
        messages = [
            {"role": "user", "content": "one"},
            {"role": "assistant", "content": "a"},
            {"role": "user", "content": "two"},
            {"role": "assistant", "content": "b"},
            {"role": "user", "content": "three"},
        ]
        self.assertEqual(keep_index(messages, 2), 2)
        self.assertEqual(keep_index(messages, 5), 0)

    def test_compact_preserves_recent_turns(self):
        provider = ScriptedProvider(["summary of old work"], make_settings())
        messages = [
            {"role": "user", "content": "old request"},
            {"role": "assistant", "content": "old answer"},
            {"role": "user", "content": "recent request"},
            {"role": "assistant", "content": "recent answer"},
            {"role": "user", "content": "current request"},
        ]
        packed = compact(provider, messages, keep_recent_turns=2)
        self.assertIsNotNone(packed)
        self.assertIn("summary of old work", packed["messages"][0]["content"])
        roles = [message["role"] for message in packed["messages"]]
        self.assertEqual(roles, ["user", "user", "assistant", "user"])
        self.assertEqual(packed["messages"][-1]["content"], "current request")
        self.assertEqual(packed["dropped"], 2)

    def test_compact_nothing_to_do(self):
        provider = ScriptedProvider([], make_settings())
        self.assertIsNone(compact(provider, [{"role": "user", "content": "only"}]))
        self.assertIsNone(compact(provider, []))


if __name__ == "__main__":
    unittest.main()
