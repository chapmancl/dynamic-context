import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dynamic_mcp.bedrock_client import ServerBedrockClient
from dynamic_mcp.converse_providers import create_converse_client
from dynamic_mcp.openai_converse import (
    OpenAIConverseClient,
    _bedrock_to_openai_request,
    _openai_to_bedrock_response,
)


class TranslationTests(unittest.TestCase):
    def test_request_translates_system_user_assistant_tool_and_tool_result(self):
        body = _bedrock_to_openai_request(
            "gpt-model",
            [
                {
                    "role": "user",
                    "content": [
                        {"text": "find"},
                        {"text": " records"},
                        {"cachePoint": {"type": "default"}},
                    ],
                },
                {
                    "role": "assistant",
                    "content": [
                        {"text": "Searching"},
                        {
                            "toolUse": {
                                "toolUseId": "call-1",
                                "name": "lookup",
                                "input": {"query": "records"},
                            }
                        },
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "toolResult": {
                                "toolUseId": "call-1",
                                "content": [{"text": "found"}, {"json": {"count": 2}}],
                            }
                        }
                    ],
                },
            ],
            system=[{"text": "Be helpful"}, {"text": "Be concise"}],
        )
        self.assertEqual(
            body,
            {
                "model": "gpt-model",
                "messages": [
                    {"role": "system", "content": "Be helpful\nBe concise"},
                    {"role": "user", "content": "find\n records"},
                    {
                        "role": "assistant",
                        "content": "Searching",
                        "tool_calls": [
                            {
                                "id": "call-1",
                                "type": "function",
                                "function": {
                                    "name": "lookup",
                                    "arguments": '{"query": "records"}',
                                },
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call-1", "content": 'found\n{"count": 2}'},
                ],
            },
        )

    def test_tool_results_come_before_text_sent_in_the_same_turn(self):
        body = _bedrock_to_openai_request("model", [
            {"role": "assistant", "content": [{"toolUse": {"toolUseId": "t1", "name": "lookup", "input": {}}}]},
            {"role": "user", "content": [
                {"text": "note"}, {"toolResult": {"toolUseId": "t1", "content": [{"text": "found"}]}},
            ]},
        ])
        self.assertEqual([message["role"] for message in body["messages"]], ["assistant", "tool", "user"])

    def test_request_translates_tools_and_inference_config(self):
        body = _bedrock_to_openai_request(
            "model",
            [{"role": "user", "content": [{"text": "hi"}]}],
            toolConfig={
                "tools": [
                    {
                        "toolSpec": {
                            "name": "lookup",
                            "description": "Find a record",
                            "inputSchema": {"json": {"type": "object", "properties": {"id": {"type": "string"}}}},
                        }
                    }
                ]
            },
            inferenceConfig={
                "maxTokens": 77,
                "temperature": 0.4,
                "topP": 0.8,
                "stopSequences": ["END"],
            },
        )
        self.assertEqual(
            body,
            {
                "model": "model",
                "messages": [{"role": "user", "content": "hi"}],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "lookup",
                            "description": "Find a record",
                            "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
                        },
                    }
                ],
                "max_completion_tokens": 77,
                "temperature": 0.4,
                "top_p": 0.8,
                "stop": ["END"],
            },
        )

    def test_text_response_maps_to_bedrock_shape(self):
        result = _openai_to_bedrock_response(
            {
                "choices": [{"message": {"role": "assistant", "content": "Hello"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
            }
        )
        self.assertEqual(
            result,
            {
                "output": {"message": {"role": "assistant", "content": [{"text": "Hello"}]}},
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 3,
                    "outputTokens": 4,
                    "totalTokens": 7,
                    "cacheReadInputTokens": 0,
                    "cacheWriteInputTokens": 0,
                },
            },
        )

    def test_tool_response_parses_arguments_and_maps_usage_and_stop_reason(self):
        result = _openai_to_bedrock_response(
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "function": {"name": "lookup", "arguments": '{"id": "a"}'},
                                },
                                {"id": "call-2", "function": {"name": "bad", "arguments": "not json"}},
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 6, "total_tokens": 11},
            }
        )
        self.assertEqual(
            result,
            {
                "output": {
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"toolUse": {"toolUseId": "call-1", "name": "lookup", "input": {"id": "a"}}},
                            {"toolUse": {"toolUseId": "call-2", "name": "bad", "input": {}}},
                        ],
                    }
                },
                "stopReason": "tool_use",
                "usage": {
                    "inputTokens": 5,
                    "outputTokens": 6,
                    "totalTokens": 11,
                    "cacheReadInputTokens": 0,
                    "cacheWriteInputTokens": 0,
                },
            },
        )

    def test_all_openai_finish_reasons_map_to_bedrock(self):
        expected = {
            "stop": "end_turn",
            "length": "max_tokens",
            "content_filter": "content_filtered",
        }
        for reason, stop_reason in expected.items():
            with self.subTest(reason=reason):
                result = _openai_to_bedrock_response(
                    {"choices": [{"message": {"content": ""}, "finish_reason": reason}]}
                )
                self.assertEqual(result["stopReason"], stop_reason)
                self.assertEqual(result["output"]["message"]["content"], [])


class ClientTests(unittest.TestCase):
    @staticmethod
    def response(data, ok=True, status=200, text=""):
        response = SimpleNamespace(
            ok=ok,
            status_code=status,
            text=text,
            json=lambda: data,
        )
        return response

    def test_openai_and_azure_use_expected_urls_headers_and_bodies(self):
        success = self.response(
            {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {},
            }
        )
        with patch("dynamic_mcp.openai_converse.requests.Session.post", return_value=success) as post:
            client = OpenAIConverseClient("https://api.example/v1/", "openai-key")
            client.converse("gpt-model", [{"role": "user", "content": [{"text": "hi"}]}])
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://api.example/v1/chat/completions")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer openai-key")
        self.assertEqual(kwargs["json"]["model"], "gpt-model")

        with patch("dynamic_mcp.openai_converse.requests.Session.post", return_value=success) as post:
            client = OpenAIConverseClient(
                "https://azure.example",
                "azure-key",
                azure=True,
                api_version="2024-10-21",
            )
            client.converse("deployment-1", [{"role": "user", "content": [{"text": "hi"}]}])
        args, kwargs = post.call_args
        self.assertEqual(
            args[0],
            "https://azure.example/openai/deployments/deployment-1/chat/completions?api-version=2024-10-21",
        )
        self.assertEqual(kwargs["headers"]["api-key"], "azure-key")
        self.assertNotIn("model", kwargs["json"])

    def test_non_success_error_is_bounded_and_redacts_api_key(self):
        api_key = "private-api-key"
        body = "x" * 995 + api_key + "y" * 20
        failed = self.response({}, ok=False, status=401, text=body)
        with patch("dynamic_mcp.openai_converse.requests.Session.post", return_value=failed):
            with self.assertRaises(RuntimeError) as ctx:
                OpenAIConverseClient("https://api.example/v1", api_key).converse(
                    "model",
                    [{"role": "user", "content": [{"text": "hi"}]}],
                )
        message = str(ctx.exception)
        self.assertIn("401", message)
        self.assertLessEqual(len(message.partition(": ")[2]), 1000)
        self.assertNotIn(api_key, message)

    def test_openai_and_azure_providers_complete_server_text_invocation(self):
        reply = self.response(
            {
                "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        )
        for provider in ("openai", "azure_openai"):
            with self.subTest(provider=provider), patch(
                "dynamic_mcp.openai_converse.requests.Session.post",
                return_value=reply,
            ) as post:
                settings = SimpleNamespace(
                    LLM_PROVIDER=provider,
                    LLM_ENDPOINT="https://api.example/v1",
                    LLM_PROVIDER_API_KEY="test-key",
                    CERTIFICATE_PATH=None,
                    LLM_MODEL_ID="deployment",
                    LLM_MAX_ITERATIONS=1,
                    agent_instructions="",
                )
                client, provider_config = create_converse_client(settings)
                self.assertIsInstance(client, OpenAIConverseClient)
                self.assertFalse(provider_config.cache_points)
                self.assertFalse(provider_config.retry_callback)
                text = asyncio.run(ServerBedrockClient(settings).invoke_converse_text("ping"))
                self.assertEqual(text, "pong")
                self.assertEqual(post.call_count, 1)

    def test_from_settings_uses_azure_version_environment_fallback(self):
        settings = SimpleNamespace(LLM_ENDPOINT="https://azure.example", LLM_PROVIDER_API_KEY="key")
        with patch.dict(os.environ, {"AZURE_OPENAI_API_VERSION": "2025-01-01"}, clear=True):
            client = OpenAIConverseClient.from_settings(settings, azure=True)
        self.assertEqual(client.api_version, "2025-01-01")


if __name__ == "__main__":
    unittest.main()
