"""Gemini provider: Converse <-> generateContent translation, the HTTP call and its registration."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from dynamic_mcp.bedrock_client import ServerBedrockClient
from dynamic_mcp.converse_providers import create_converse_client
from dynamic_mcp.gemini_converse import GeminiConverseClient

KEY = "secret-key-123"
MODEL = "gemini-2.5-pro"
DEFAULT_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
SETTINGS = {
    "TOOL_NAME": "demo", "IS_LOCAL": True, "aws_region": "us-east-1",
    "LLM_MODEL_ID": MODEL, "LLM_MAX_ITERATIONS": 1, "mcp_config_db": "cfg",
    "mcp_config_col": "tools", "memory_db": "cfg", "agent_instructions": "be brief",
}
SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "city": {"type": "string", "default": "Paris"},
        "filters": {
            "type": "object",
            "additionalProperties": True,
            "properties": {"tags": {"type": "array", "items": {"type": "object", "additionalProperties": False, "default": {}}}},
        },
    },
    "required": ["city"],
}
CLEAN_SCHEMA = {
    "type": "object",
    "properties": {
        "city": {"type": "string"},
        "filters": {
            "type": "object",
            "properties": {"tags": {"type": "array", "items": {"type": "object"}}},
        },
    },
    "required": ["city"],
}
MESSAGES = [
    {"role": "user", "content": [{"text": "weather?"}, {"cachePoint": {"type": "default"}}]},
    {"role": "assistant", "content": [
        {"text": "checking"},
        {"toolUse": {"toolUseId": "t1", "name": "get_weather", "input": {"city": "Oslo"}}},
        {"toolUse": {"toolUseId": "t2", "name": "get_time", "input": {}}},
    ]},
    {"role": "user", "content": [
        {"toolResult": {"toolUseId": "t2", "content": [{"json": {"hour": 9}}]}},
        {"toolResult": {"toolUseId": "t1", "content": [{"text": "cold"}, {"text": "windy"}]}},
        {"cachePoint": {"type": "default"}},
    ]},
]
SYSTEM = [{"text": "be brief"}, {"cachePoint": {"type": "default"}}, {"text": "use tools"}]
TOOL_CONFIG = {"tools": [
    {"toolSpec": {"name": "get_weather", "description": "Weather.", "inputSchema": {"json": SCHEMA}}},
    {"toolSpec": {"name": "ping", "description": "Ping.", "inputSchema": {"json": {"type": "object", "properties": {}}}}},
]}
TEXT_REPLY = {
    "candidates": [{"content": {"role": "model", "parts": [{"text": "hel"}, {"text": "lo"}]}, "finishReason": "STOP"}],
    "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3, "totalTokenCount": 10},
}
CALL_REPLY = {
    "candidates": [{"content": {"role": "model", "parts": [
        {"text": "on it"},
        {"functionCall": {"name": "get_weather", "args": {"city": "Oslo"}}},
        {"functionCall": {"name": "get_weather", "args": {"city": "Rome"}}},
        {"functionCall": {"id": "call-9", "name": "ping", "args": {}}},
    ]}, "finishReason": "STOP"}],
    "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7},
}


def reply(status=200, body=None, text=""):
    response = MagicMock()
    response.ok = 200 <= status < 300
    response.status_code = status
    response.json.return_value = body
    response.text = text
    return response


def client(**kwargs):
    return GeminiConverseClient(base_url=kwargs.pop("base_url", ""), api_key=KEY, **kwargs)


def converse_with(response, **call):
    gemini = client()
    with patch.object(gemini._session, "post", return_value=response) as post:
        result = gemini.converse(modelId=MODEL, messages=[{"role": "user", "content": [{"text": "hi"}]}], **call)
    return result, post


class RequestTranslationTests(unittest.TestCase):
    def sent_body(self, **call):
        _, post = converse_with(reply(body=TEXT_REPLY), **call)
        return post.call_args.kwargs["json"]

    def test_conversation_with_a_tool_round_translates_to_a_generate_content_body(self):
        gemini = client()
        with patch.object(gemini._session, "post", return_value=reply(body=TEXT_REPLY)) as post:
            gemini.converse(modelId=MODEL, messages=MESSAGES, system=SYSTEM)

        self.assertEqual(post.call_args.kwargs["json"], {
            "systemInstruction": {"parts": [{"text": "be brief"}, {"text": "use tools"}]},
            "contents": [
                {"role": "user", "parts": [{"text": "weather?"}]},
                {"role": "model", "parts": [
                    {"text": "checking"},
                    {"functionCall": {"name": "get_weather", "args": {"city": "Oslo"}}},
                    {"functionCall": {"name": "get_time", "args": {}}},
                ]},
                {"role": "user", "parts": [
                    {"functionResponse": {"name": "get_time", "response": {"content": {"hour": 9}}}},
                    {"functionResponse": {"name": "get_weather", "response": {"content": "cold\nwindy"}}},
                ]},
            ],
        })

    def test_tool_config_becomes_function_declarations_without_unsupported_schema_keys(self):
        body = self.sent_body(toolConfig=TOOL_CONFIG)

        self.assertEqual(body["tools"], [{"functionDeclarations": [
            {"name": "get_weather", "description": "Weather.", "parameters": CLEAN_SCHEMA},
            {"name": "ping", "description": "Ping."},
        ]}])

    def test_inference_config_becomes_generation_config(self):
        body = self.sent_body(inferenceConfig={"maxTokens": 99, "temperature": 0.2, "topP": 0.9, "stopSequences": ["END"]})

        self.assertEqual(
            body["generationConfig"],
            {"maxOutputTokens": 99, "temperature": 0.2, "topP": 0.9, "stopSequences": ["END"]},
        )

    def test_request_without_optional_parts_sends_only_contents(self):
        self.assertEqual(list(self.sent_body()), ["contents"])


class ResponseTranslationTests(unittest.TestCase):
    def test_text_reply_translates_to_the_converse_shape(self):
        result, _ = converse_with(reply(body=TEXT_REPLY))

        self.assertEqual(result, {
            "output": {"message": {"role": "assistant", "content": [{"text": "hel"}, {"text": "lo"}]}},
            "stopReason": "end_turn",
            "usage": {
                "inputTokens": 7, "outputTokens": 3, "totalTokens": 10,
                "cacheReadInputTokens": 0, "cacheWriteInputTokens": 0,
            },
        })

    def test_function_calls_become_tool_uses_with_unique_ids_and_a_tool_use_stop(self):
        result, _ = converse_with(reply(body=CALL_REPLY))

        content = result["output"]["message"]["content"]
        uses = [block["toolUse"] for block in content if "toolUse" in block]
        self.assertEqual(content[0], {"text": "on it"})
        self.assertEqual([(u["name"], u["input"]) for u in uses],
                         [("get_weather", {"city": "Oslo"}), ("get_weather", {"city": "Rome"}), ("ping", {})])
        self.assertEqual(uses[2]["toolUseId"], "call-9")
        self.assertEqual(len({u["toolUseId"] for u in uses}), 3)
        self.assertTrue(all(u["toolUseId"] for u in uses))
        self.assertEqual(result["stopReason"], "tool_use")

    def test_finish_reasons_map_to_converse_stop_reasons(self):
        for finish, expected in [("MAX_TOKENS", "max_tokens"), ("SAFETY", "content_filtered"),
                                 ("RECITATION", "content_filtered"), ("STOP", "end_turn")]:
            body = {"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": finish}]}
            result, _ = converse_with(reply(body=body))
            self.assertEqual(result["stopReason"], expected, finish)

    def test_blocked_candidate_without_content_returns_empty_content(self):
        body = {"candidates": [{"finishReason": "SAFETY"}]}

        result, _ = converse_with(reply(body=body))

        self.assertEqual(result["output"]["message"]["content"], [])
        self.assertEqual(result["usage"]["totalTokens"], 0)


class HttpCallTests(unittest.TestCase):
    def test_call_posts_to_the_model_url_with_the_key_in_a_header_only(self):
        _, post = converse_with(reply(body=TEXT_REPLY))

        self.assertEqual(post.call_args.args, (DEFAULT_URL,))
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], KEY)
        self.assertNotIn(KEY, DEFAULT_URL)
        self.assertNotIn(KEY, str(post.call_args.kwargs["json"]))

    def test_custom_endpoint_and_certificate_are_used(self):
        gemini = client(base_url="https://gw.example/v1beta/", verify="/certs/ca.pem", timeout=7)
        with patch.object(gemini._session, "post", return_value=reply(body=TEXT_REPLY)) as post:
            gemini.converse(modelId=MODEL, messages=[])

        self.assertEqual(post.call_args.args, (f"https://gw.example/v1beta/models/{MODEL}:generateContent",))
        self.assertEqual(post.call_args.kwargs["verify"], "/certs/ca.pem")
        self.assertEqual(post.call_args.kwargs["timeout"], 7)

    def test_failed_call_raises_with_a_truncated_body_and_never_the_key(self):
        with self.assertRaises(RuntimeError) as raised:
            converse_with(reply(status=403, text=f"{KEY} " + "x" * 5000))

        message = str(raised.exception)
        self.assertIn("403", message)
        self.assertNotIn(KEY, message)
        self.assertLessEqual(len(message), 1200)

    def test_reply_without_candidates_raises_with_a_truncated_body(self):
        with self.assertRaises(RuntimeError) as raised:
            converse_with(reply(body={"promptFeedback": {"blockReason": "SAFETY"}}, text="y" * 5000))

        self.assertIn("no candidates", str(raised.exception))
        self.assertLessEqual(len(str(raised.exception)), 1200)

    def test_settings_supply_endpoint_key_and_certificate(self):
        gemini = GeminiConverseClient.from_settings(
            SimpleNamespace(LLM_ENDPOINT="https://gw.example/v1beta", LLM_PROVIDER_API_KEY=KEY, CERTIFICATE_PATH="/c.pem")
        )

        self.assertEqual((gemini.base_url, gemini.api_key, gemini.verify), ("https://gw.example/v1beta", KEY, "/c.pem"))

    def test_settings_default_to_the_public_endpoint(self):
        gemini = GeminiConverseClient.from_settings(SimpleNamespace())

        self.assertEqual(gemini.base_url, "https://generativelanguage.googleapis.com/v1beta")


class GeminiProviderTests(unittest.IsolatedAsyncioTestCase):
    def settings(self):
        return SimpleNamespace(**SETTINGS, LLM_PROVIDER="gemini", LLM_PROVIDER_API_KEY=KEY)

    def test_gemini_resolves_through_the_registry_without_cache_points_or_retry_callback(self):
        gemini, provider = create_converse_client(self.settings())

        self.assertIsInstance(gemini, GeminiConverseClient)
        self.assertFalse(provider.cache_points)
        self.assertFalse(provider.retry_callback)

    async def test_server_client_completes_invoke_converse_text_against_a_patched_reply(self):
        server_client = ServerBedrockClient(self.settings())
        with patch.object(server_client.converse_client._session, "post", return_value=reply(body=TEXT_REPLY)) as post:
            text = await server_client.invoke_converse_text("ping")

        self.assertEqual(text, "hello")
        self.assertEqual(post.call_args.args, (DEFAULT_URL,))
        self.assertEqual(post.call_args.kwargs["json"]["contents"], [{"role": "user", "parts": [{"text": "ping"}]}])


if __name__ == "__main__":
    unittest.main()
