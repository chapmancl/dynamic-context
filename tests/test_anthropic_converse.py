"""Claude API provider: Converse <-> Messages translation, the HTTP call and its registration."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from dynamic_mcp.anthropic_converse import AnthropicConverseClient
from dynamic_mcp.bedrock_client import ServerBedrockClient
from dynamic_mcp.converse_providers import create_converse_client

KEY = "secret-key-123"
MODEL = "claude-opus-5-6"
DEFAULT_URL = "https://api.anthropic.com/v1/messages"
CACHED = {"cache_control": {"type": "ephemeral"}}
CACHE_POINT = {"cachePoint": {"type": "default"}}
SETTINGS = {
    "TOOL_NAME": "demo", "IS_LOCAL": True, "aws_region": "us-east-1",
    "LLM_MODEL_ID": MODEL, "LLM_MAX_ITERATIONS": 3, "mcp_config_db": "cfg",
    "mcp_config_col": "tools", "memory_db": "cfg", "agent_instructions": "be brief",
}
SCHEMA = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
WEATHER = {"toolSpec": {"name": "get_weather", "description": "Weather.", "inputSchema": {"json": SCHEMA}}}
TEXT_REPLY = {
    "role": "assistant",
    "content": [{"type": "text", "text": "hel"}, {"type": "text", "text": "lo"}],
    "stop_reason": "end_turn",
    "usage": {
        "input_tokens": 7, "output_tokens": 3,
        "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20,
    },
}
THINKING = {"type": "thinking", "thinking": "", "signature": "sig-1"}
TOOL_USE = {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "Oslo"}}
TOOL_REPLY = {
    "role": "assistant",
    "content": [THINKING, {"type": "text", "text": "checking"}, TOOL_USE],
    "stop_reason": "tool_use",
    "usage": {"input_tokens": 5, "output_tokens": 2},
}


def reply(status=200, body=None, text=""):
    response = MagicMock()
    response.ok = 200 <= status < 300
    response.status_code = status
    response.json.return_value = body
    response.text = text
    return response


def converse_with(response, messages=None, **call):
    claude = AnthropicConverseClient(base_url="", api_key=KEY)
    messages = messages or [{"role": "user", "content": [{"text": "hi"}]}]
    with patch.object(claude._session, "post", return_value=response) as post:
        result = claude.converse(modelId=MODEL, messages=messages, **call)
    return result, post


class RequestTranslationTests(unittest.TestCase):
    def sent(self, **call):
        _, post = converse_with(reply(body=TEXT_REPLY), **call)
        return post.call_args.kwargs

    def test_minimal_request_sends_only_the_required_fields(self):
        self.assertEqual(self.sent()["json"], {
            "model": MODEL, "max_tokens": 16000,
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        })

    def test_tool_round_translates_with_errors_and_json_results(self):
        body = self.sent(messages=[
            {"role": "user", "content": "weather?"},
            {"role": "assistant", "content": [
                {"text": "checking"},
                {"toolUse": {"toolUseId": "t1", "name": "get_weather", "input": {"city": "Oslo"}}},
                {"toolUse": {"toolUseId": "t2", "name": "get_time", "input": {}}},
            ]},
            {"role": "user", "content": [
                {"toolResult": {"toolUseId": "t1", "content": [{"text": "cold"}, {"json": {"c": -4}}]}},
                {"toolResult": {"toolUseId": "t2", "content": [{"text": "boom"}], "status": "error"}},
            ]},
        ])["json"]

        self.assertEqual(body["messages"], [
            {"role": "user", "content": [{"type": "text", "text": "weather?"}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "checking"},
                {"type": "tool_use", "id": "t1", "name": "get_weather", "input": {"city": "Oslo"}},
                {"type": "tool_use", "id": "t2", "name": "get_time", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": 'cold\n{"c": -4}'},
                {"type": "tool_result", "tool_use_id": "t2", "content": "boom", "is_error": True},
            ]},
        ])
        self.assertNotIn("thinking", body)

    def test_cache_points_mark_the_block_before_them(self):
        body = self.sent(
            messages=[{"role": "user", "content": [{"text": "hi"}, CACHE_POINT]}],
            system=[{"text": "be brief"}, CACHE_POINT, {"text": "use tools"}],
            toolConfig={"tools": [WEATHER, CACHE_POINT]},
        )["json"]

        self.assertEqual(body["system"], [
            {"type": "text", "text": "be brief", **CACHED}, {"type": "text", "text": "use tools"},
        ])
        self.assertEqual(body["tools"], [
            {"name": "get_weather", "description": "Weather.", "input_schema": SCHEMA, **CACHED},
        ])
        self.assertEqual(body["messages"][0]["content"], [{"type": "text", "text": "hi", **CACHED}])

    def test_cache_point_with_nothing_cacheable_before_it_is_dropped(self):
        body = self.sent(messages=[
            {"role": "user", "content": [CACHE_POINT, {"text": "hi"}]},
            {"role": "assistant", "content": [
                {"reasoningContent": {"reasoningText": {"text": "", "signature": "s"}}}, CACHE_POINT,
            ]},
        ])["json"]

        self.assertNotIn("cache_control", str(body))

    def test_empty_text_and_empty_messages_are_left_out(self):
        body = self.sent(messages=[
            {"role": "user", "content": [{"text": "hi"}, {"text": ""}]},
            {"role": "assistant", "content": []},
        ])["json"]

        self.assertEqual(body["messages"], [{"role": "user", "content": [{"type": "text", "text": "hi"}]}])

    def test_sampling_settings_are_not_sent_and_are_reported(self):
        with self.assertLogs("dynamic_mcp.anthropic_converse", "WARNING") as logs:
            body = self.sent(inferenceConfig={
                "maxTokens": 99, "temperature": 0.2, "topP": 0.9, "stopSequences": ["END"],
            })["json"]

        self.assertEqual((body["max_tokens"], body["stop_sequences"]), (99, ["END"]))
        self.assertNotIn("temperature", body)
        self.assertNotIn("top_p", body)
        self.assertIn("temperature, topP", logs.output[0])


class ResponseTranslationTests(unittest.TestCase):
    def test_text_reply_translates_and_counts_cached_input(self):
        result, _ = converse_with(reply(body=TEXT_REPLY))

        self.assertEqual(result, {
            "output": {"message": {"role": "assistant", "content": [{"text": "hel"}, {"text": "lo"}]}},
            "stopReason": "end_turn",
            "usage": {
                "inputTokens": 127, "outputTokens": 3, "totalTokens": 130,
                "cacheReadInputTokens": 100, "cacheWriteInputTokens": 20,
            },
        })

    def test_thinking_survives_a_round_trip_unchanged(self):
        redacted = {"type": "redacted_thinking", "data": "opaque"}
        first, _ = converse_with(reply(body={**TOOL_REPLY, "content": [THINKING, redacted, TOOL_USE]}))

        _, post = converse_with(reply(body=TEXT_REPLY), messages=[
            {"role": "user", "content": [{"text": "weather?"}]},
            first["output"]["message"],
            {"role": "user", "content": [{"toolResult": {"toolUseId": "toolu_1", "content": [{"text": "cold"}]}}]},
        ])

        sent = post.call_args.kwargs
        self.assertEqual(first["stopReason"], "tool_use")
        self.assertEqual(sent["json"]["messages"][1]["content"], [THINKING, redacted, TOOL_USE])
        self.assertEqual(sent["json"]["thinking"], {
            "type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"},
        })
        self.assertEqual(sent["headers"]["anthropic-beta"], "thinking-binding-controls-2026-08-01")

    def test_refusal_is_content_filtered_and_drops_partial_output(self):
        body = {**TOOL_REPLY, "stop_reason": "refusal", "stop_details": {"type": "refusal", "category": "cyber"}}
        with self.assertLogs("dynamic_mcp.anthropic_converse", "WARNING") as logs:
            result, _ = converse_with(reply(body=body))

        self.assertEqual(result["stopReason"], "content_filtered")
        self.assertEqual(result["output"]["message"]["content"], [])
        self.assertIn("cyber", logs.output[0])

    def test_other_stop_reasons_and_unknown_blocks(self):
        for reason in ("max_tokens", "stop_sequence"):
            body = {"content": [{"type": "new_kind"}, {"type": "text", "text": "x"}], "stop_reason": reason}
            result, _ = converse_with(reply(body=body))
            self.assertEqual(result["stopReason"], reason)
            self.assertEqual(result["output"]["message"]["content"], [{"text": "x"}])


class HttpCallTests(unittest.TestCase):
    def test_call_posts_with_the_key_in_a_header_only(self):
        _, post = converse_with(reply(body=TEXT_REPLY))

        self.assertEqual(post.call_args.args, (DEFAULT_URL,))
        self.assertEqual(post.call_args.kwargs["headers"], {
            "Content-Type": "application/json", "x-api-key": KEY, "anthropic-version": "2026-10-21",
        })
        self.assertNotIn(KEY, str(post.call_args.kwargs["json"]))

    def test_settings_supply_endpoint_key_and_certificate(self):
        for endpoint in ("https://gw.example", "https://gw.example/v1/"):
            claude = AnthropicConverseClient.from_settings(
                SimpleNamespace(LLM_ENDPOINT=endpoint, LLM_PROVIDER_API_KEY=KEY, CERTIFICATE_PATH="/c.pem")
            )
            with patch.object(claude._session, "post", return_value=reply(body=TEXT_REPLY)) as post:
                claude.converse(modelId=MODEL, messages=[])

            self.assertEqual(post.call_args.args, ("https://gw.example/v1/messages",))
            self.assertEqual(post.call_args.kwargs["verify"], "/c.pem")

    def test_failed_call_raises_with_a_truncated_body_and_never_the_key(self):
        with self.assertRaises(RuntimeError) as raised:
            converse_with(reply(status=401, text="x" * 995 + KEY + "y" * 5000))

        message = str(raised.exception)
        self.assertIn("401", message)
        self.assertNotIn(KEY[:5], message)
        self.assertLessEqual(len(message), 1200)


class AnthropicProviderTests(unittest.IsolatedAsyncioTestCase):
    def server_client(self):
        return ServerBedrockClient(
            SimpleNamespace(**SETTINGS, LLM_PROVIDER="anthropic", LLM_PROVIDER_API_KEY=KEY)
        )

    def test_anthropic_resolves_through_the_registry_with_cache_points(self):
        claude, provider = create_converse_client(
            SimpleNamespace(**SETTINGS, LLM_PROVIDER="Anthropic", LLM_PROVIDER_API_KEY=KEY)
        )

        self.assertIsInstance(claude, AnthropicConverseClient)
        self.assertTrue(provider.cache_points)
        self.assertFalse(provider.retry_callback)

    async def test_server_client_completes_invoke_converse_text(self):
        server_client = self.server_client()
        with patch.object(server_client.converse_client._session, "post", return_value=reply(body=TEXT_REPLY)):
            self.assertEqual(await server_client.invoke_converse_text("ping"), "hello")

    async def test_server_client_runs_a_tool_loop_with_caching_and_thinking(self):
        calls = []

        async def run_tool(name, tool_input):
            calls.append((name, tool_input))
            return "cold"

        server_client = self.server_client()
        server_client.configure_tools([WEATHER], run_tool)
        replies = [reply(body=TOOL_REPLY), reply(body=TEXT_REPLY)]
        with patch.object(server_client.converse_client._session, "post", side_effect=replies) as post:
            result = await server_client.invoke_client_with_tools_text(prompt="weather?")

        self.assertEqual(calls, [("get_weather", {"city": "Oslo"})])
        self.assertEqual(result["response_text"], "hel lo")
        second = post.call_args_list[1].kwargs["json"]
        self.assertEqual(second["system"], [{"type": "text", "text": "be brief", **CACHED}])
        self.assertEqual(second["tools"][-1]["cache_control"], CACHED["cache_control"])
        self.assertIn({"role": "assistant", "content": TOOL_REPLY["content"]}, second["messages"])
        self.assertIn(
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "cold"}]},
            second["messages"],
        )


if __name__ == "__main__":
    unittest.main()
