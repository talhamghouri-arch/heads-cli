"""OpenAI-compatible and Anthropic wire-format tests against local servers."""

from __future__ import annotations

import json
import unittest
import unittest.mock

from heads.providers import build_provider
from heads.providers.anthropic import _convert_messages
from heads.providers.base import ProviderError
from tests.helpers import FakeOpenAIServer, make_settings, text_chunks, tool_chunks


class OpenAITests(unittest.TestCase):
    def test_streaming_text(self):
        with FakeOpenAIServer([text_chunks("hello world", (12, 3))]) as server:
            provider = build_provider(make_settings(base_url=server.base_url), None)
            chunks: list[str] = []
            response = provider.complete(
                [{"role": "user", "content": "hi"}], [], "system prompt", chunks.append
            )
        self.assertEqual(response.content, "hello world")
        self.assertEqual("".join(chunks), "hello world")
        self.assertEqual(response.usage.input_tokens, 12)
        self.assertEqual(response.usage.output_tokens, 3)
        self.assertEqual(response.stop_reason, "stop")
        self.assertEqual(server.requests[0]["messages"][0]["role"], "system")

    def test_streaming_tool_calls(self):
        with FakeOpenAIServer([tool_chunks("read", {"path": "a.py"}, "call_9")]) as server:
            provider = build_provider(make_settings(base_url=server.base_url), None)
            response = provider.complete([{"role": "user", "content": "read"}], [{"type": "function"}], "sys")
        self.assertEqual(len(response.tool_calls), 1)
        call = response.tool_calls[0]
        self.assertEqual(call.id, "call_9")
        self.assertEqual(call.name, "read")
        self.assertEqual(call.arguments, {"path": "a.py"})
        self.assertEqual(response.stop_reason, "tool_calls")

    def test_malformed_tool_arguments_are_flagged(self):
        chunks = [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "bad_1",
                                    "type": "function",
                                    "function": {"name": "read", "arguments": "{not json"},
                                }
                            ]
                        },
                    }
                ]
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        ]
        with FakeOpenAIServer([chunks]) as server:
            provider = build_provider(make_settings(base_url=server.base_url), None)
            response = provider.complete([{"role": "user", "content": "read"}], [], "sys")
        self.assertEqual(response.tool_calls[0].name, "read")
        self.assertIn("invalid JSON", response.tool_calls[0].parse_error or "")

    def test_json_response_fallback(self):
        payload = {
            "__json__": {
                "choices": [
                    {
                        "message": {"content": "json answer"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            }
        }
        with FakeOpenAIServer([payload]) as server:
            provider = build_provider(make_settings(base_url=server.base_url), None)
            response = provider.complete([{"role": "user", "content": "hi"}], [], "sys")
        self.assertEqual(response.content, "json answer")
        self.assertEqual(response.usage.input_tokens, 4)

    def test_stream_options_400_fallback(self):
        error = {"__status__": 400, "message": "stream_options is not supported"}
        with FakeOpenAIServer([error, text_chunks("ok")]) as server:
            provider = build_provider(make_settings(base_url=server.base_url, max_retries=0), None)
            response = provider.complete([{"role": "user", "content": "hi"}], [], "sys")
        self.assertEqual(response.content, "ok")
        self.assertIn("stream_options", server.requests[0])
        self.assertNotIn("stream_options", server.requests[1])

    def test_list_models(self):
        with FakeOpenAIServer([]) as server:
            provider = build_provider(make_settings(base_url=server.base_url), None)
            models = provider.list_models()
        self.assertEqual(models, ["fake-model", "other-model"])

    def test_retry_after_header_is_parsed_and_honoured(self):
        from heads.providers import http as http_mod

        self.assertEqual(http_mod._retry_after({"Retry-After": "12"}), 12.0)
        self.assertEqual(http_mod._retry_after({"Retry-After": "600"}), 120.0)
        self.assertIsNone(http_mod._retry_after({}))
        self.assertIsNone(http_mod._retry_after({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}))
        with unittest.mock.patch.object(http_mod.time, "sleep") as sleep:
            http_mod.sleep_before_retry(0, 25.0)
        sleep.assert_called_once_with(25.0)
        with unittest.mock.patch.object(http_mod.time, "sleep") as sleep:
            http_mod.sleep_before_retry(0)
        self.assertLess(sleep.call_args.args[0], 1.0)

    def test_http_error_has_actionable_hint(self):
        error = {"__status__": 401, "message": "bad key"}
        with FakeOpenAIServer([error]) as server:
            provider = build_provider(make_settings(base_url=server.base_url, max_retries=0), None)
            with self.assertRaises(ProviderError) as caught:
                provider.complete([{"role": "user", "content": "hi"}], [], "sys")
        self.assertIn("401", str(caught.exception))
        self.assertIn("bad key", str(caught.exception))
        self.assertIn("Authentication failed", str(caught.exception))

    def test_user_image_parts(self):
        with FakeOpenAIServer([text_chunks("ok")]) as server:
            provider = build_provider(make_settings(base_url=server.base_url), None)
            provider.complete(
                [
                    {
                        "role": "user",
                        "content": "what is this",
                        "images": [
                            {
                                "name": "a.png",
                                "media_type": "image/png",
                                "data": "QUJD",
                                "bytes": 3,
                            }
                        ],
                    }
                ],
                [],
                "system",
            )
        user = [item for item in server.requests[0]["messages"] if item["role"] == "user"][0]
        self.assertIsInstance(user["content"], list)
        self.assertEqual(user["content"][0], {"type": "text", "text": "what is this"})
        self.assertEqual(user["content"][1]["type"], "image_url")
        self.assertEqual(
            user["content"][1]["image_url"]["url"], "data:image/png;base64,QUJD"
        )

    def test_user_image_only_has_no_empty_text_part(self):
        with FakeOpenAIServer([text_chunks("ok")]) as server:
            provider = build_provider(make_settings(base_url=server.base_url), None)
            provider.complete(
                [
                    {
                        "role": "user",
                        "content": "",
                        "images": [
                            {"name": "a.png", "media_type": "image/png", "data": "QUJD"}
                        ],
                    }
                ],
                [],
                "system",
            )
        user = [item for item in server.requests[0]["messages"] if item["role"] == "user"][0]
        self.assertEqual(len(user["content"]), 1)
        self.assertEqual(user["content"][0]["type"], "image_url")


class AnthropicTests(unittest.TestCase):
    def _events(self, items: list[dict]) -> list[dict]:
        return items

    def test_streaming_text(self):
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 9, "output_tokens": 0}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hello "}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "world"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
            {"type": "message_stop"},
        ]
        with FakeOpenAIServer([events]) as server:
            provider = build_provider(make_settings(base_url=server.base_url, kind="anthropic"), None)
            chunks: list[str] = []
            response = provider.complete([{"role": "user", "content": "hi"}], [], "sys", chunks.append)
        self.assertEqual(response.content, "Hello world")
        self.assertEqual("".join(chunks), "Hello world")
        self.assertEqual(response.usage.input_tokens, 9)
        self.assertEqual(response.usage.output_tokens, 2)
        self.assertEqual(response.stop_reason, "end_turn")

    def test_streaming_tool_use(self):
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 5, "output_tokens": 0}}},
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {}},
            },
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"path":'}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": ' "a.py"}'}},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 3}},
            {"type": "message_stop"},
        ]
        with FakeOpenAIServer([events]) as server:
            provider = build_provider(make_settings(base_url=server.base_url, kind="anthropic"), None)
            response = provider.complete([{"role": "user", "content": "hi"}], [], "sys")
        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(response.tool_calls[0].id, "toolu_1")
        self.assertEqual(response.tool_calls[0].name, "read")
        self.assertEqual(response.tool_calls[0].arguments, {"path": "a.py"})
        self.assertEqual(response.stop_reason, "tool_use")

    def test_json_response_fallback(self):
        payload = {
            "__json__": {
                "content": [{"type": "text", "text": "json anthropic"}],
                "usage": {"input_tokens": 3, "output_tokens": 1},
                "stop_reason": "end_turn",
            }
        }
        with FakeOpenAIServer([payload]) as server:
            provider = build_provider(make_settings(base_url=server.base_url, kind="anthropic"), None)
            response = provider.complete([{"role": "user", "content": "hi"}], [], "sys")
        self.assertEqual(response.content, "json anthropic")
        self.assertEqual(response.usage.output_tokens, 1)

    def test_message_conversion_for_tools(self):
        converted = _convert_messages(
            [
                {"role": "user", "content": "read it"},
                {
                    "role": "assistant",
                    "content": "checking",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "read", "arguments": '{"path": "a.py"}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "contents"},
            ]
        )
        self.assertEqual([item["role"] for item in converted], ["user", "assistant", "user"])
        self.assertEqual(converted[1]["content"][1]["type"], "tool_use")
        self.assertEqual(converted[1]["content"][1]["input"], {"path": "a.py"})
        self.assertEqual(converted[2]["content"][0]["type"], "tool_result")
        self.assertEqual(converted[2]["content"][0]["tool_use_id"], "call_1")

    def test_image_conversion_to_base64_block(self):
        converted = _convert_messages(
            [
                {
                    "role": "user",
                    "content": "what is this",
                    "images": [
                        {"name": "a.png", "media_type": "image/png", "data": "QUJD"}
                    ],
                }
            ]
        )
        blocks = converted[0]["content"]
        self.assertEqual(blocks[0], {"type": "text", "text": "what is this"})
        self.assertEqual(blocks[1]["type"], "image")
        self.assertEqual(blocks[1]["source"]["type"], "base64")
        self.assertEqual(blocks[1]["source"]["media_type"], "image/png")
        self.assertEqual(blocks[1]["source"]["data"], "QUJD")

    def test_image_only_user_message(self):
        converted = _convert_messages(
            [
                {
                    "role": "user",
                    "content": "",
                    "images": [{"media_type": "image/jpeg", "data": "QUJD"}],
                }
            ]
        )
        self.assertEqual(len(converted[0]["content"]), 1)
        self.assertEqual(converted[0]["content"][0]["type"], "image")

    def test_prompt_cache_marks_system_and_tools(self):
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 3, "output_tokens": 0}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "read a file",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]
        with FakeOpenAIServer([events]) as server:
            provider = build_provider(make_settings(base_url=server.base_url, kind="anthropic"), None)
            provider.complete([{"role": "user", "content": "hi"}], tools, "sys")
        request = server.requests[0]
        self.assertIsInstance(request["system"], list)
        self.assertEqual(request["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertEqual(request["tools"][-1]["cache_control"], {"type": "ephemeral"})

    def test_prompt_cache_can_be_disabled(self):
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 3, "output_tokens": 0}}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ]
        with FakeOpenAIServer([events]) as server:
            provider = build_provider(
                make_settings(base_url=server.base_url, kind="anthropic", prompt_cache=False), None
            )
            provider.complete([{"role": "user", "content": "hi"}], [], "sys")
        self.assertEqual(server.requests[0]["system"], "sys")



if __name__ == "__main__":
    unittest.main()
