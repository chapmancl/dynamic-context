"""Model-provider selection: the registry, its built-ins, and the seam a new provider plugs into."""

import ast
from pathlib import Path
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import dynamic_mcp
from dynamic_mcp.bedrock_client import ServerBedrockClient
from dynamic_mcp.converse_providers import PROVIDERS, Provider, create_converse_client, register_provider
from dynamic_mcp.grove_converse import GroveConverseClient

SETTINGS = {
    "TOOL_NAME": "demo", "IS_LOCAL": True, "aws_region": "us-east-1",
    "LLM_MODEL_ID": "model", "LLM_MAX_ITERATIONS": 1, "mcp_config_db": "cfg",
    "mcp_config_col": "tools", "memory_db": "cfg", "agent_instructions": "be brief",
}


def settings(**overrides):
    return SimpleNamespace(**{**SETTINGS, **overrides})


class FakeConverse:
    def __init__(self):
        self.calls = []

    def converse(self, modelId, messages, system=None, toolConfig=None, inferenceConfig=None, **ignored):
        self.calls.append({"modelId": modelId, "messages": messages, "extra": sorted(ignored)})
        return {
            "output": {"message": {"role": "assistant", "content": [{"text": "pong"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 1, "outputTokens": 1},
        }


class ProviderSelectionTests(unittest.TestCase):
    def test_bedrock_is_the_default_provider(self):
        client, provider = create_converse_client(settings())

        self.assertEqual(client.meta.service_model.service_name, "bedrock-runtime")
        self.assertTrue(provider.cache_points)
        self.assertFalse(provider.retry_callback)

    def test_grove_is_selected_by_name_in_any_case(self):
        client, provider = create_converse_client(settings(LLM_PROVIDER="Grove"))

        self.assertIsInstance(client, GroveConverseClient)
        self.assertFalse(provider.cache_points)
        self.assertTrue(provider.retry_callback)

    def test_unknown_provider_is_rejected_with_the_registered_names(self):
        with self.assertRaisesRegex(ValueError, "'nope'.*bedrock.*grove"):
            create_converse_client(settings(LLM_PROVIDER="nope"))

    def test_grove_client_is_built_without_importing_boto3(self):
        code = (
            "import sys\n"
            "from types import SimpleNamespace\n"
            "from dynamic_mcp.bedrock_client import ServerBedrockClient\n"
            f"ServerBedrockClient(SimpleNamespace(LLM_PROVIDER='grove', **{SETTINGS!r}))\n"
            "print('boto3' in sys.modules)\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "False")

    def test_bedrock_provider_requires_the_aws_extra(self):
        with patch.dict(sys.modules, {"boto3": None}):
            with self.assertRaisesRegex(
                ImportError,
                r'LLM_PROVIDER=bedrock needs dynamic-mcp\[aws\]: pip install "dynamic-mcp\[aws\]"',
            ):
                create_converse_client(settings())

    def test_no_module_level_aws_imports_and_botocore_imports_are_guarded(self):
        root = Path(dynamic_mcp.__file__).parent
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            parents = {
                child: parent
                for parent in ast.walk(tree)
                for child in ast.iter_child_nodes(parent)
            }
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports_boto3 = any(alias.name == "boto3" for alias in node.names)
                    imports_botocore = any(alias.name.startswith("botocore") for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    imports_boto3 = node.module == "boto3"
                    imports_botocore = bool(node.module and node.module.startswith("botocore"))
                else:
                    continue
                if imports_boto3:
                    parent = parents.get(node)
                    while parent and not isinstance(
                        parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
                    ):
                        parent = parents.get(parent)
                    self.assertIsNotNone(parent, f"module-level boto3 import in {path}")
                if imports_botocore:
                    parent = parents.get(node)
                    guarded = False
                    while parent:
                        if isinstance(parent, ast.Try) and any(
                            isinstance(handler.type, ast.Name) and handler.type.id == "ImportError"
                            for handler in parent.handlers
                        ):
                            guarded = True
                            break
                        parent = parents.get(parent)
                    self.assertTrue(guarded, f"unguarded botocore import in {path}")

    def test_building_a_grove_server_client_never_imports_boto3(self):
        code = (
            "import sys\n"
            "import dynamic_mcp.server\n"
            "from types import SimpleNamespace\n"
            "from dynamic_mcp.bedrock_client import ServerBedrockClient\n"
            "settings = SimpleNamespace(LLM_PROVIDER='grove', LLM_ENDPOINT='https://grove.example', "
            "LLM_PROVIDER_API_KEY='k', CERTIFICATE_PATH=None, LLM_MODEL_ID='model', "
            "LLM_MAX_ITERATIONS=1, EMBEDDING_MODEL_ID='voyage-4', agent_instructions='')\n"
            "ServerBedrockClient(settings)\n"
            "print('boto3' in sys.modules)\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "False")

    def test_cache_points_need_both_the_provider_and_the_setting(self):
        register_provider("fake", Provider(lambda settings: FakeConverse()))
        self.addCleanup(PROVIDERS.pop, "fake", None)

        self.assertTrue(ServerBedrockClient(settings()).enable_cache_points)
        self.assertFalse(ServerBedrockClient(settings(ENABLE_CACHE_POINTS=False)).enable_cache_points)
        self.assertFalse(ServerBedrockClient(settings(LLM_PROVIDER="fake")).enable_cache_points)


class RegisteredProviderTests(unittest.IsolatedAsyncioTestCase):
    def register(self, **flags):
        fake = FakeConverse()
        register_provider("fake", Provider(lambda settings: fake, **flags))
        self.addCleanup(PROVIDERS.pop, "fake", None)
        return fake

    async def test_registered_provider_answers_invoke_converse_text(self):
        fake = self.register()

        text = await ServerBedrockClient(settings(LLM_PROVIDER="fake")).invoke_converse_text("ping")

        self.assertEqual(text, "pong")
        self.assertEqual(
            fake.calls,
            [{"modelId": "model", "messages": [{"role": "user", "content": [{"text": "ping"}]}], "extra": []}],
        )

    async def test_provider_asking_for_retry_progress_is_passed_the_callback(self):
        fake = self.register(retry_callback=True)

        await ServerBedrockClient(settings(LLM_PROVIDER="fake")).invoke_converse_text("ping")

        self.assertEqual(fake.calls[0]["extra"], ["_on_retry"])


if __name__ == "__main__":
    unittest.main()
