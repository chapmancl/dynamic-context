"""Module selection, the extension point, and the auth split, without a live database."""

import base64
import copy
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import fastmcp
from fastapi.testclient import TestClient

import dynamic_mcp
from dynamic_mcp import remote_modules
from dynamic_mcp.addon import AddonInfo
from dynamic_mcp.agent import PromptAgent
from dynamic_mcp.bedrock_client import BedrockClient, ServerBedrockClient
from dynamic_mcp.config_store import ConfigStore
from dynamic_mcp.mongo_token_verifier import MongoTokenVerifier
from dynamic_mcp.server import DynamicMCPServer, ToolModule
from dynamic_mcp.token_service import generate_jwt
from dynamic_mcp.tools import QueryStep
from test_remote_modules import FakeHttp

SETTINGS = {
    "TOOL_NAME": "demo", "IS_LOCAL": True, "aws_region": "us-east-1",
    "LLM_MODEL_ID": "model", "LLM_MAX_ITERATIONS": 1, "mcp_config_db": "cfg",
    "mcp_config_col": "tools", "memory_db": "cfg", "agent_instructions": "be brief",
}
AGENT = {"agent_name": "tester", "agent_key": "key-1", "scope": ["read"]}
AUTH = {"Authorization": "Bearer t"}
KEY = "k" * 40
DOMAIN_CONFIG = {
    "Name": "demo",
    "module_info": {
        "title": "Demo", "description": "Demo domain", "database": "db",
        "url": "example.invalid", "collection": "items",
    },
    "tools": {
        "get_collection_info": {"description": "Collection info."},
        "find_items": {
            "handler": "vector_search", "description": "Find items.", "collection": "items",
            "parameters": {"query_text": {"type": "str", "description": "What to find."}},
            "required": ["query_text"],
        },
    },
}
MEMORY_TOOLS = [
    "get_instructions", "intake", "list_sessions", "query", "recall", "reflect",
    "schema_declare", "strategy_recall", "strategy_store",
]
AGENT_TOOLS = [
    "define_query_function", "delete_query_function", "fetch_url", "list_mongodb_doc_sources",
    "promote_query_function", "read_github", "read_mongodb_blog", "run_prompt", "search_mongodb_docs",
]
# Every HTTP route and MCP mount the host served before it was split into modules.
HOST_ROUTES = [
    "/", "/agent", "/agent/llm_tools", "/auth/verify", "/demo", "/demo/collection_info", "/demo/health",
    "/demo/llm_tools", "/demo/prompt/{strategy_key}",
    "/demo/reset", "/health", "/llm_history/save", "/memory",
    "/memory/collection_info", "/memory/get_instructions", "/memory/instructions",
    "/memory/llm_tools", "/metrics", "/tools_config", "/vectorize",
]


def make_server(modules):
    server = DynamicMCPServer(SimpleNamespace(**SETTINGS), modules=modules)
    server.store.check_authorization = lambda token: (True, dict(AGENT))
    return server


def make_default_server(config=DOMAIN_CONFIG, modules=("query", "memory", "agent")):
    """The built-in modules (all three by default), reading the tool config from a fake collection."""
    server = make_server(list(modules))
    collection = MagicMock()
    collection.find_one.side_effect = lambda *args, **kwargs: copy.deepcopy(config)
    collection.find.side_effect = lambda *args, **kwargs: [{**copy.deepcopy(config), "active": True}]
    server.store.mongo_client.sync_connect_to_mongodb = lambda: True
    server.store.mongo_client.get_collection = lambda name=None: collection
    return server


class EchoModule(ToolModule):
    info = AddonInfo(name="echo", version="0.1", contract_version=1, summary="Test module.")

    def register_tools(self):
        @self.tool()
        async def shout(text: str) -> dict:
            """Upper-case the text."""
            return {"text": text.upper()}

        @self.mcp.tool()
        async def unexposed() -> dict:
            """Registered on the MCP server but never exposed by the module."""
            return {}


class ModuleSelectionTests(unittest.TestCase):
    def test_memory_only_mounts_memory_and_nothing_else(self):
        server = make_server(["memory"])
        server._ping_config_db = lambda: None

        with TestClient(server.build_app()) as client:
            paths = {route.path for route in client.app.routes}
            self.assertIn("/memory", paths)
            self.assertNotIn("/agent", paths)
            self.assertNotIn("/demo", paths)
            self.assertEqual(client.get("/").json(), {"message": "OK", "status": "running"})
            self.assertEqual(client.get("/tools_config").status_code, 401)
            self.assertEqual(client.get("/tools_config", headers=AUTH).json()["available_tools"], ["memory"])
            self.assertEqual(client.get("/memory/llm_tools", headers=AUTH).json()["count"], 9)
            self.assertEqual(client.get("/agent/llm_tools", headers=AUTH).status_code, 404)
            health = client.get("/health").json()
            self.assertEqual((health["status"], health["connected"]), ("healthy", True))

    def test_memory_only_does_not_import_query_or_agent_code(self):
        code = (
            "import sys\n"
            "from types import SimpleNamespace\n"
            "from dynamic_mcp.server import DynamicMCPServer\n"
            f"DynamicMCPServer(SimpleNamespace(**{SETTINGS!r}), modules=['memory']).build_app()\n"
            "unused = ('dynamic_mcp.agent', 'dynamic_mcp.tools', 'dynamic_mcp.mongo_mcp_middleware')\n"
            "print(sorted(name for name in sys.modules if name.startswith(unused)))\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "[]")

    def test_unknown_module_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "'nope' is not installed"):
            make_server(["memory", "nope"]).build_app()

    def test_agent_without_memory_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "'agent' also needs \\['memory'\\]"):
            make_server(["query", "agent"]).build_app()

    def test_module_enabled_twice_is_rejected(self):
        server = make_server(["memory"])
        server.add_module(EchoModule())
        server.add_module(EchoModule())
        with self.assertRaisesRegex(ValueError, "'echo' is enabled more than once"):
            server.build_app()

    def test_module_added_in_code_joins_discovery(self):
        server = make_server(["memory"])
        server.add_module(EchoModule())
        with TestClient(server.build_app()) as client:
            self.assertEqual(client.get("/tools_config", headers=AUTH).json()["available_tools"], ["memory", "echo"])
            self.assertEqual(client.get("/echo/llm_tools", headers=AUTH).json(), {"tools": [], "count": 0})

    def test_every_model_call_in_the_package_names_a_method_the_clients_have(self):
        # invoke_model is the boto3 runtime call, not a method of these clients.
        defined = set(dir(ServerBedrockClient)) | {"invoke_model"}
        called = set()
        for path in Path(dynamic_mcp.__file__).parent.rglob("*.py"):
            called |= set(re.findall(r"\.(invoke_\w+)\(", path.read_text(encoding="utf-8")))
        self.assertEqual(called - defined, set())


CATALOG = [
    {"toolSpec": {"name": name, "description": ""}}
    for name in ("demo_find_items", "other_find_items", "demo_count", "memory_recall")
]


def tool_names(tools):
    return [tool["toolSpec"]["name"] for tool in tools]


class SubAgentToolsAndModelClientTests(unittest.IsolatedAsyncioTestCase):
    def test_a_sub_agent_gets_the_named_tools_and_always_the_memory_tools(self):
        agent = PromptAgent(settings=None, mcp_call_fn=None, tool_catalog=CATALOG)
        self.assertEqual(tool_names(agent._build_tool_config(["demo_count"])), ["demo_count", "memory_recall"])
        self.assertEqual(
            tool_names(agent._build_tool_config(["other.find_items"])), ["other_find_items", "memory_recall"]
        )

    def test_a_tool_name_without_its_endpoint_selects_nothing(self):
        agent = PromptAgent(settings=None, mcp_call_fn=None, tool_catalog=CATALOG)
        self.assertEqual(tool_names(agent._build_tool_config(["find_items"])), ["memory_recall"])

    def test_a_sub_agent_is_offered_bypass_on_domain_tools_but_not_on_memory_tools(self):
        catalog = [
            {"toolSpec": {"name": name, "inputSchema": {"json": {"type": "object", "properties": {}}}}}
            for name in ("demo_find_items", "memory_recall")
        ]
        tools = PromptAgent(settings=None, mcp_call_fn=None, tool_catalog=catalog)._build_tool_config(None)

        offered = {tool["toolSpec"]["name"]: "bypass" in tool["toolSpec"]["inputSchema"]["json"]["properties"] for tool in tools}
        self.assertEqual(offered, {"demo_find_items": True, "memory_recall": False})
        self.assertEqual(catalog[0]["toolSpec"]["inputSchema"]["json"]["properties"], {})

    async def test_text_reply_separates_tagged_json_from_the_answer(self):
        client = ServerBedrockClient(SimpleNamespace(**SETTINGS))
        reply = {
            "history": [{"role": "assistant", "content": [{"text": 'Done. [JSON_DATA_START]{"n": 1}[JSON_DATA_END]'}]}],
            "usage": {"totalTokens": 3},
        }
        with patch.object(BedrockClient, "invoke_client_with_tools", AsyncMock(return_value=reply)) as invoke:
            result = await client.invoke_client_with_tools_text(prompt="count", context="ctx")
        self.assertEqual(
            (result["response_text"], result["jsondata"], result["usage"]), ("Done.", {"n": 1}, {"totalTokens": 3})
        )
        sent = invoke.await_args.kwargs["request"]["messages"]
        self.assertEqual(sent, [{"role": "user", "content": [{"text": "count\nUse the following data for Context: ctx"}]}])


class ExtensionModuleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = make_server(["memory"])
        self.server.add_module(EchoModule())
        self.server.build_app()
        self.echo = self.server.modules["echo"]

    async def test_exposed_tool_is_listed_and_callable_over_mcp(self):
        async with fastmcp.Client(self.echo.mcp) as client:
            self.assertEqual([tool.name for tool in await client.list_tools()], ["shout"])
            result = await client.call_tool("shout", {"text": "hi"})
            self.assertEqual(result.data, {"text": "HI"})

    async def test_unexposed_tool_is_blocked_by_the_gate(self):
        async with fastmcp.Client(self.echo.mcp) as client:
            with self.assertRaisesRegex(Exception, "'unexposed' is not available"):
                await client.call_tool("unexposed", {})

    async def test_in_process_calls_route_by_module_prefix(self):
        self.assertEqual(await self.server.call_prefixed(None, "echo_shout", {"text": "hi"}), (True, {"text": "HI"}))
        self.assertEqual(await self.server.call_prefixed(None, "echo_unexposed", {}), (False, None))
        self.assertEqual(await self.server.call_prefixed(None, "other_shout", {}), (False, None))

    async def test_the_bypass_flag_is_accepted_and_ignored_on_every_kind_of_call(self):
        async with fastmcp.Client(self.echo.mcp) as client:
            result = await client.call_tool("shout", {"text": "hi", "bypass": True})
        self.assertEqual(result.data, {"text": "HI"})
        self.assertEqual(
            await self.server.call_prefixed(None, "echo_shout", {"text": "hi", "bypass": True}), (True, {"text": "HI"})
        )


class DefaultModulesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = make_default_server()
        self.app = self.server.build_app()

    async def tool_names(self, module):
        async with fastmcp.Client(self.server.modules[module].mcp) as client:
            return sorted(tool.name for tool in await client.list_tools())

    async def test_routes_match_the_host_before_the_module_split(self):
        generated = ("/openapi.json", "/docs", "/redoc")
        paths = sorted(route.path for route in self.app.routes if not route.path.startswith(generated))
        self.assertEqual(paths, HOST_ROUTES)

    async def test_each_endpoint_lists_only_its_own_tools(self):
        self.assertEqual(await self.tool_names("query"), ["find_items", "get_collection_info"])
        self.assertEqual(await self.tool_names("memory"), MEMORY_TOOLS)
        self.assertEqual(await self.tool_names("agent"), AGENT_TOOLS)

    async def test_data_domain_blocks_raw_handlers_and_other_modules_tools(self):
        async with fastmcp.Client(self.server.modules["query"].mcp) as client:
            for tool_name in ("vector_search", "intake", "run_prompt"):
                with self.assertRaisesRegex(Exception, f"'{tool_name}' is not available"):
                    await client.call_tool(tool_name, {"query_text": "x"})

    async def test_sub_agent_catalog_covers_every_module_but_not_run_prompt(self):
        names = [spec["toolSpec"]["name"] for spec in self.server.tool_catalog()]
        self.assertEqual(names[:2], ["demo_get_collection_info", "demo_find_items"])
        self.assertEqual(sorted(names[2:11]), [f"memory_{name}" for name in MEMORY_TOOLS])
        self.assertEqual(
            sorted(names[11:]), [f"agent_{name}" for name in AGENT_TOOLS if name != "run_prompt"]
        )

    async def test_run_prompt_is_never_dispatched_in_process(self):
        self.assertEqual(await self.server.call_prefixed(None, "agent_run_prompt", {}), (False, None))

    async def test_sub_agents_are_offered_the_catalog_of_the_mounted_modules(self):
        self.assertEqual(self.server.modules["agent"].sub_agent_tools(), self.server.tool_catalog())


class SplitHostTests(unittest.IsolatedAsyncioTestCase):
    async def test_memory_and_agent_run_without_a_data_domain(self):
        server = make_default_server(modules=["memory", "agent"])
        paths = {route.path for route in server.build_app().routes}
        self.assertLessEqual({"/memory", "/agent"}, paths)
        self.assertNotIn("/demo", paths)
        async with fastmcp.Client(server.modules["agent"].mcp) as client:
            self.assertEqual(sorted(tool.name for tool in await client.list_tools()), AGENT_TOOLS)

    async def test_sub_agents_on_a_host_without_a_data_domain_are_offered_every_active_domain(self):
        server = make_default_server(modules=["memory", "agent"])
        server.build_app()
        names = [spec["toolSpec"]["name"] for spec in server.modules["agent"].sub_agent_tools()]
        self.assertEqual(names[:2], ["demo_get_collection_info", "demo_find_items"])
        self.assertEqual(sorted(names[2:11]), [f"memory_{name}" for name in MEMORY_TOOLS])
        self.assertNotIn("agent_run_prompt", names)
        server.store.mongo_client.get_collection().find.assert_called_with({"active": True})

    async def test_sub_agent_calls_stay_in_process_only_for_tools_this_host_serves(self):
        server = make_default_server(modules=["memory", "agent"])
        server.build_app()
        server.modules["memory"].dispatch["list_sessions"] = AsyncMock(return_value={"sessions": []})
        self.assertEqual(await server.call_prefixed(None, "memory_list_sessions", {}), (True, {"sessions": []}))
        # Not handled here, so the sub-agent sends it over HTTP to the host that owns the domain.
        self.assertEqual(await server.call_prefixed(None, "demo_find_items", {"query_text": "x"}), (False, None))

    async def test_a_data_domain_runs_without_memory_or_agent(self):
        server = make_default_server(modules=["query"])
        paths = {route.path for route in server.build_app().routes}
        self.assertIn("/demo", paths)
        self.assertFalse({"/memory", "/agent"} & paths)
        async with fastmcp.Client(server.modules["query"].mcp) as client:
            self.assertEqual(
                sorted(tool.name for tool in await client.list_tools()), ["find_items", "get_collection_info"]
            )
        self.assertEqual(
            [spec["toolSpec"]["name"] for spec in server.tool_catalog()],
            ["demo_get_collection_info", "demo_find_items"],
        )

    async def test_steps_added_in_code_are_registered_without_a_data_domain(self):
        server = make_default_server(modules=["memory", "agent"])
        step = type("Extra", (QueryStep,), {"uses": "extra"})()
        server.add_step(step)
        server.build_app()
        self.assertIs(server.handler_registry().step("extra"), step)


INVOKER = {**AGENT, "scope": ["read", "llm:invoke"]}
OTHER_DOMAIN = {"Name": "other", "active": True, "tools": {"lookup": {"description": "Look up a record."}}}
STRATEGY = {
    "_id": "s4", "strategy_key": "claims_report", "version_seq": 4,
    "content": "Find the items, then look each one up in the other domain.",
    "payload": {"tools": ["demo_find_items", "other_lookup"], "playbook": ["find", "look up"]},
}
FOUND = {"strategies": [STRATEGY], "count": 1}
MEMORY_CATALOG = [f"memory_{name}" for name in MEMORY_TOOLS]


class FakeRemoteHost:
    """Stands in for the MCP client to another host: records each call and replies with text."""

    calls = []
    replies = {}

    def __init__(self, config, timeout=None):
        ((_, host),) = config["mcpServers"].items()
        self.url, self.authorization = host["url"], host["headers"]["Authorization"]
        self.session = SimpleNamespace(send_request=self.send_request)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send_request(self, request, result_type):
        params = request.root.params
        FakeRemoteHost.calls.append((self.url, params.name, params.arguments, self.authorization))
        text = FakeRemoteHost.replies.get(params.name, '{"rows": 2}')
        return SimpleNamespace(content=[SimpleNamespace(text=text)], structuredContent=None)


class StrategyPromptRouteTests(unittest.TestCase):
    """POST /<domain>/prompt/<strategy_key> runs the latest version of a strategy as a sub-agent."""

    def setUp(self):
        FakeRemoteHost.calls, FakeRemoteHost.replies = [], {}

    def make_host(self, modules=("query", "memory", "agent"), recalled=FOUND):
        """A host outside single-domain mode; a second domain, 'other', is active on another host."""
        with patch.dict(SETTINGS, {"IS_LOCAL": False}):
            server = make_default_server(modules=modules)
        collection = server.store.mongo_client.get_collection()
        collection.find.side_effect = lambda *args, **kwargs: [
            {**copy.deepcopy(DOMAIN_CONFIG), "active": True}, copy.deepcopy(OTHER_DOMAIN),
        ]
        collection.distinct.return_value = ["demo", "other"]
        server.store.check_authorization = lambda token: (True, dict(INVOKER))
        server.store.save_llm_conversation = MagicMock(return_value="run-1")
        client = TestClient(server.build_app())
        if "memory" in modules:
            server.modules["memory"].dispatch["strategy_recall"] = AsyncMock(return_value=recalled)
        return server, client

    def run_strategy(self, client, tool_calls=(), body=None):
        """POST the route with the model replaced; returns the reply and what the sub-agent's model was given."""
        seen = {}

        async def model(llm, prompt=None, context=None):
            seen.update(prompt=prompt, context=context, tools=tool_names(llm.mcp_tools))
            seen["tool_results"] = [await llm.mcp_call(name, arguments) for name, arguments in tool_calls]
            return {"response_text": "done"}

        with patch.object(ServerBedrockClient, "invoke_client_with_tools_text", model), \
                patch("fastmcp.Client", FakeRemoteHost), \
                patch.dict(os.environ, {"MONGO_MCP_ROOT": "https://mcp.example"}):
            reply = client.post(
                "/demo/prompt/claims_report", headers=AUTH,
                json={"context": {"region": "north"}} if body is None else body,
            )
        return reply, seen

    def test_the_sub_agent_starts_with_the_strategy_in_its_prompt_and_the_strategys_tools(self):
        server, client = self.make_host()
        reply, seen = self.run_strategy(client)

        self.assertEqual(reply.status_code, 200)
        body = reply.json()
        self.assertEqual(
            (body["strategy_key"], body["strategy_version"], body["response_text"], body["status"]),
            ("claims_report", 4, "done", "complete"),
        )
        recall = server.modules["memory"].dispatch["strategy_recall"]
        recall.assert_awaited_once()
        self.assertEqual(recall.await_args.kwargs["name"], "claims_report")
        self.assertIn(STRATEGY["content"], seen["prompt"])
        self.assertIn('"playbook": ["find", "look up"]', seen["prompt"])
        self.assertNotIn("Use memory tools to load it", seen["prompt"])
        self.assertEqual(seen["context"], '{"region": "north"}')
        self.assertEqual(seen["tools"][:2], ["demo_find_items", "other_lookup"])
        self.assertEqual(sorted(seen["tools"][2:]), MEMORY_CATALOG)
        saved, agent_key, domain, key = server.store.save_llm_conversation.call_args.args
        self.assertEqual((saved["status"], agent_key, domain, key), ("complete", "key-1", "demo", "claims_report"))

    def test_the_sub_agent_can_call_a_tool_of_another_data_domain(self):
        _, client = self.make_host()
        _, seen = self.run_strategy(client, tool_calls=[("other_lookup", {"id": 1})])

        self.assertEqual(seen["tool_results"], ['{"rows": 2}'])
        self.assertEqual(
            FakeRemoteHost.calls, [("https://mcp.example/other/mcp", "lookup", {"id": 1}, "Bearer t")]
        )

    def test_a_bypassed_result_goes_to_the_reply_and_the_history_and_not_to_the_model(self):
        server, client = self.make_host()
        render = {"jsonDataType": "geospatial_scatter", "markers": [{"id": 1}, {"id": 2}], "summary": {"total": 2}}
        FakeRemoteHost.replies = {"lookup": json.dumps({"results": [render], "count": 1})}

        reply, seen = self.run_strategy(client, tool_calls=[("other_lookup", {"id": 1, "bypass": True})])

        ack = json.loads(seen["tool_results"][0])
        self.assertEqual((ack["status"], ack["count"], ack["summary"]), ("bypassed", 2, {"total": 2}))
        self.assertNotIn("markers", seen["tool_results"][0])
        self.assertEqual(
            FakeRemoteHost.calls, [("https://mcp.example/other/mcp", "lookup", {"id": 1}, "Bearer t")]
        )
        artifacts = [{"tool": "other_lookup", "data": render}]
        self.assertEqual(reply.json()["artifacts"], artifacts)
        self.assertEqual(server.store.save_llm_conversation.call_args.args[0]["artifacts"], artifacts)

    def test_a_run_that_bypasses_nothing_has_no_artifacts(self):
        _, client = self.make_host()
        reply, _ = self.run_strategy(client, tool_calls=[("other_lookup", {"id": 1})])
        self.assertNotIn("artifacts", reply.json())

    def test_a_host_with_only_a_data_domain_reads_the_strategy_from_the_memory_host(self):
        _, client = self.make_host(modules=["query"])
        FakeRemoteHost.replies = {"strategy_recall": json.dumps(FOUND)}
        reply, seen = self.run_strategy(client)

        self.assertEqual(reply.status_code, 200)
        self.assertEqual(
            FakeRemoteHost.calls,
            [("https://mcp.example/memory/mcp", "strategy_recall", {"name": "claims_report"}, "Bearer t")],
        )
        self.assertEqual(seen["tools"][:2], ["demo_find_items", "other_lookup"])
        self.assertEqual(sorted(seen["tools"][2:]), MEMORY_CATALOG)

    def test_a_run_is_refused_before_any_sub_agent_starts(self):
        cases = (
            ("an unknown key", {"strategies": [], "count": 0}, None, 404),
            ("memory failing", {"error": "strategy_recall failed"}, None, 502),
            ("no context", FOUND, {}, 400),
        )
        for label, recalled, body, status in cases:
            with self.subTest(label):
                _, client = self.make_host(recalled=recalled)
                reply, seen = self.run_strategy(client, body=body)
                self.assertEqual((reply.status_code, seen), (status, {}))

    def test_a_caller_without_the_invoke_scope_is_refused(self):
        server, client = self.make_host()
        server.store.check_authorization = lambda token: (True, dict(AGENT))
        reply, seen = self.run_strategy(client)
        self.assertEqual((reply.status_code, seen), (403, {}))


class ConfigStoreAuthTests(unittest.TestCase):
    def make_store(self):
        store = ConfigStore(SimpleNamespace(**SETTINGS))
        store.mongo_client = MagicMock()
        store.mongo_client.get_collection.return_value.find_one.return_value = {**AGENT, "pvk": KEY}
        return store

    def test_valid_token_returns_the_identity_without_its_key(self):
        allowed, record = self.make_store().check_authorization(generate_jwt("tester", "key-1", KEY))
        self.assertTrue(allowed)
        self.assertEqual(record, AGENT)

    def test_token_signed_with_another_key_is_rejected_and_returns_no_record(self):
        result = self.make_store().check_authorization(generate_jwt("tester", "key-1", "x" * 40))
        self.assertEqual(result, (False, None))

    def test_token_for_another_agent_name_is_rejected(self):
        result = self.make_store().check_authorization(generate_jwt("someone-else", "key-1", KEY))
        self.assertEqual(result, (False, None))


class SystemPromptTests(unittest.TestCase):
    def build(self, agent_instructions, stored):
        settings = SimpleNamespace(**{**SETTINGS, "agent_instructions": agent_instructions})
        with patch("dynamic_mcp.server.app.ConfigStore") as store_class:
            store = store_class.return_value
            if isinstance(stored, Exception):
                store.master_instructions.side_effect = stored
            else:
                store.master_instructions.return_value = stored
            server = DynamicMCPServer(settings, modules=["memory"])
        return server, store

    def test_without_a_file_the_stored_master_instructions_are_the_system_prompt(self):
        server, store = self.build("", "## blueprint")
        store.master_instructions.assert_called_once_with("cfg")
        self.assertEqual(server.llm_client.system, [{"text": "## blueprint"}])
        self.assertEqual(server.settings.agent_instructions, "## blueprint")

    def test_an_instructions_file_wins_and_memory_is_not_read(self):
        server, store = self.build("be brief", "## blueprint")
        store.master_instructions.assert_not_called()
        self.assertEqual(server.llm_client.system, [{"text": "be brief"}])

    def test_an_unreachable_memory_leaves_no_system_prompt(self):
        server, _ = self.build("", ConnectionError("down"))
        self.assertIsNone(server.llm_client.system)

    def test_the_store_reads_the_latest_version(self):
        store = ConfigStore(SimpleNamespace(**SETTINGS))
        store.mongo_client = MagicMock()
        collection = store.mongo_client.client.__getitem__.return_value.__getitem__.return_value
        collection.find_one.return_value = {"content": "  text \n"}
        self.assertEqual(store.master_instructions("mem"), "text")
        store.mongo_client.client.__getitem__.assert_called_with("mem")
        collection.find_one.assert_called_once_with(
            {"strategy_key": "master_instructions"}, sort=[("version_seq", -1)], projection={"content": 1}
        )
        collection.find_one.return_value = None
        self.assertEqual(store.master_instructions("mem"), "")


def unsigned_token(header, payload):
    """A token nobody signed: the claims are whatever the sender wrote."""
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part(header)}.{part(payload)}.{part('not-a-signature')}"


FORGED_RS256 = unsigned_token(
    {"alg": "RS256", "typ": "JWT", "api_key": "key-1"},
    {"username": "admin", "agent_name": "tester", "scope": "read write fn_define fn_publish"},
)


class McpTokenVerifierTests(unittest.IsolatedAsyncioTestCase):
    def make_verifier(self, strict):
        store = ConfigStore(SimpleNamespace(**SETTINGS))
        store.mongo_client = MagicMock()
        store.mongo_client.get_collection.return_value.find_one.return_value = {**AGENT, "pvk": KEY}
        return MongoTokenVerifier(store, strict=strict), store

    async def test_auth_enabled_accepts_a_token_signed_with_the_stored_key(self):
        verifier, _ = self.make_verifier(strict=True)
        access = await verifier.verify_token(generate_jwt("tester", "key-1", KEY))
        self.assertEqual(
            (access.client_id, access.scopes, access.claims),
            ("key-1", ["read"], {"agent_name": "tester", "username": "tester", "aliases": []}),
        )

    async def test_auth_enabled_rejects_an_unsigned_rs256_token(self):
        verifier, _ = self.make_verifier(strict=True)
        self.assertIsNone(await verifier.verify_token(FORGED_RS256))

    async def test_auth_enabled_rejects_a_token_signed_with_another_key(self):
        verifier, _ = self.make_verifier(strict=True)
        self.assertIsNone(await verifier.verify_token(generate_jwt("tester", "key-1", "x" * 40)))

    async def test_auth_disabled_reads_identity_from_the_token_without_the_database(self):
        verifier, store = self.make_verifier(strict=False)
        access = await verifier.verify_token(FORGED_RS256)
        self.assertEqual(access.client_id, "admin")
        self.assertEqual(access.scopes, ["read", "write", "fn_define", "fn_publish"])
        store.mongo_client.get_collection.assert_not_called()


VERIFY_URL = "http://auth.example/auth/verify"
CALLER = {"agent_key": "key-1", "agent_name": "tester", "scope": ["read", "llm:invoke"]}


class FakeVerifyEndpoint:
    """Stands in for httpx.post to another host's /auth/verify."""

    def __init__(self, status=200, body=None):
        self.status, self.body, self.requests = status, CALLER if body is None else body, []

    def __call__(self, url, headers=None, timeout=None):
        self.requests.append((url, headers["Authorization"]))
        return SimpleNamespace(status_code=self.status, json=lambda: self.body)


def call_tool(client, mount, token, tool, arguments):
    """Call one tool over the mount's streamable-HTTP endpoint and return the structured result."""
    reply = client.post(
        f"/{mount}/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
    )
    if reply.status_code != 200:
        return reply.status_code, None
    text = reply.text
    body = json.loads(next(line[5:] for line in text.splitlines() if line.startswith("data:"))) \
        if reply.headers["content-type"].startswith("text/event-stream") else reply.json()
    return 200, body["result"]["structuredContent"]


class DetachedHostTests(unittest.TestCase):
    """MCP_AUTH_URL: an addon-only host with no database, checking tokens at another host."""

    def make(self, verify=None, modules=()):
        patches = [
            patch.dict(os.environ, {"MCP_AUTH_URL": VERIFY_URL}),
            patch("httpx.post", verify or FakeVerifyEndpoint()),
            patch("dynamic_mcp.server.app.ConfigStore"),
            patch("dynamic_mcp.server.app.ServerBedrockClient"),
        ]
        mocks = [patcher.start() for patcher in patches]
        for patcher in patches:
            self.addCleanup(patcher.stop)
        server = DynamicMCPServer(SimpleNamespace(**SETTINGS), modules=list(modules))
        server.add_module(EchoModule())
        return server, mocks[2], mocks[3]

    def test_it_builds_no_database_store_and_no_model_client(self):
        server, config_store, model_client = self.make()
        server.build_app()
        config_store.assert_not_called()
        model_client.assert_not_called()
        self.assertEqual((server.store, server.llm_client), (None, None))

    def test_health_is_healthy_with_no_database_check(self):
        server, _, _ = self.make()
        with TestClient(server.build_app()) as client:
            health = client.get("/health").json()
        self.assertEqual(health["status"], "healthy")

    def test_a_tool_runs_over_mcp_for_a_token_the_verify_endpoint_accepts(self):
        verify = FakeVerifyEndpoint(200)
        server, _, _ = self.make(verify)
        with TestClient(server.build_app()) as client:
            status, result = call_tool(client, "echo", "caller-jwt", "shout", {"text": "hi"})
        self.assertEqual((status, result), (200, {"text": "HI"}))
        self.assertEqual(verify.requests, [(VERIFY_URL, "Bearer caller-jwt")])

    def test_a_token_the_verify_endpoint_refuses_gets_a_401(self):
        server, _, _ = self.make(FakeVerifyEndpoint(401))
        with TestClient(server.build_app()) as client:
            self.assertEqual(call_tool(client, "echo", "caller-jwt", "shout", {"text": "hi"})[0], 401)
            self.assertEqual(client.get("/tools_config", headers=AUTH).status_code, 401)

    def test_a_token_checked_within_the_period_is_not_asked_again(self):
        verify = FakeVerifyEndpoint(200)
        server, _, _ = self.make(verify)
        with TestClient(server.build_app()) as client:
            call_tool(client, "echo", "caller-jwt", "shout", {"text": "a"})
            call_tool(client, "echo", "caller-jwt", "shout", {"text": "b"})
        self.assertEqual(len(verify.requests), 1)

    def test_only_routes_that_need_no_database_are_served(self):
        server, _, _ = self.make()
        paths = {route.path for route in server.build_app().routes}
        self.assertLessEqual({"/", "/health", "/tools_config", "/echo", "/echo/llm_tools"}, paths)
        self.assertFalse({"/vectorize", "/llm_history/save", "/metrics", "/auth/verify"} & paths)

    def test_the_built_in_modules_are_refused(self):
        message = "MCP_AUTH_URL is for addon-only hosts; query, memory and agent need MongoDB."
        for modules in (["memory"], ["query"], ["agent", "memory"], None):
            with self.subTest(modules=modules), patch.dict(os.environ, {"MCP_AUTH_URL": VERIFY_URL}):
                os.environ.pop("MCP_MODULES", None)
                with self.assertRaisesRegex(ValueError, message):
                    DynamicMCPServer(SimpleNamespace(**SETTINGS), modules=modules)

    def test_the_cache_period_comes_from_the_environment(self):
        for value, expected in (("5", 5), ("0", 0)):
            with self.subTest(value), patch.dict(os.environ, {"MCP_AUTH_URL": VERIFY_URL, "MCP_AUTH_CACHE_SECONDS": value}):
                server = DynamicMCPServer(SimpleNamespace(**SETTINGS), modules=[])
                self.assertEqual(server.auth.identity_store.cache_seconds, expected)
        with patch.dict(os.environ, {"MCP_AUTH_URL": VERIFY_URL, "MCP_AUTH_CACHE_SECONDS": "soon"}):
            with self.assertRaisesRegex(ValueError, "MCP_AUTH_CACHE_SECONDS must be a whole number"):
                DynamicMCPServer(SimpleNamespace(**SETTINGS), modules=[])


class VerifyRouteTests(unittest.TestCase):
    """POST /auth/verify answers with the caller's identity, for hosts that run without a database."""

    def make_client(self, record):
        server = make_server(["memory"])
        server._ping_config_db = lambda: None
        server.store.check_authorization = lambda token: record
        return TestClient(server.build_app())

    def test_a_valid_token_gets_exactly_the_identity_and_nothing_secret(self):
        stored = {**AGENT, "_id": "mongo-id", "pvk": KEY, "email": "x@example.com"}
        with self.make_client((True, stored)) as client:
            reply = client.post("/auth/verify", headers={"Authorization": "Bearer my-jwt"})
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(reply.json(), {"agent_key": "key-1", "agent_name": "tester", "scope": ["read"], "aliases": []})
        self.assertNotIn(KEY, reply.text)
        self.assertNotIn("my-jwt", reply.text)

    def test_an_invalid_or_missing_token_gets_a_401(self):
        with self.make_client((False, None)) as client:
            self.assertEqual(client.post("/auth/verify", headers=AUTH).status_code, 401)
            self.assertEqual(client.post("/auth/verify").status_code, 401)


class RemoteModuleStartupTests(unittest.TestCase):
    def build(self, server=None, **env):
        server = server or make_server(["memory"])
        server._ping_config_db = lambda: None
        with patch.dict(os.environ, env):
            return server.build_app()

    def test_a_valid_setting_starts_the_host(self):
        self.build(MCP_REMOTE_MODULES="files,reports=http://reports.example", MONGO_MCP_ROOT="http://lb")

    def test_a_malformed_entry_is_refused(self):
        with self.assertRaisesRegex(ValueError, "MCP_REMOTE_MODULES entry '1files'"):
            self.build(MCP_REMOTE_MODULES="1files", MONGO_MCP_ROOT="http://lb")

    def test_a_bare_name_with_no_root_is_refused(self):
        with patch.dict(os.environ):
            os.environ.pop("MONGO_MCP_ROOT", None)
            with self.assertRaisesRegex(ValueError, "'files' with no base URL, and MONGO_MCP_ROOT is not set"):
                self.build(MCP_REMOTE_MODULES="files")

    def test_a_module_this_host_serves_is_refused_by_module_name_and_by_mount(self):
        with self.assertRaisesRegex(ValueError, "'memory', which this host also serves"):
            self.build(MCP_REMOTE_MODULES="memory", MONGO_MCP_ROOT="http://lb")
        with self.assertRaisesRegex(ValueError, "'demo', which this host also serves"):
            self.build(make_default_server(modules=["query"]), MCP_REMOTE_MODULES="demo", MONGO_MCP_ROOT="http://lb")


class RemoteModuleSubAgentTests(unittest.TestCase):
    """A sub-agent is offered the tools of modules other pods serve and calls them where they live."""

    make_host = StrategyPromptRouteTests.make_host
    run_strategy = StrategyPromptRouteTests.run_strategy

    ENV = {"MCP_REMOTE_MODULES": "files=https://files.example,reports", "MONGO_MCP_ROOT": "https://mcp.example"}
    WITH_REMOTE = {**STRATEGY, "payload": {"tools": ["demo_find_items", "files_list_files", "reports_summary"]}}

    def setUp(self):
        FakeRemoteHost.calls, FakeRemoteHost.replies = [], {}
        remote_modules.clear_cache()
        self.addCleanup(remote_modules.clear_cache)
        env = patch.dict(os.environ, self.ENV)
        env.start()
        self.addCleanup(env.stop)

    def serve_tool_lists(self, **replies):
        def spec(name):
            schema = {"json": {"type": "object", "properties": {}}}
            return {"tools": [{"toolSpec": {"name": name, "description": "", "inputSchema": schema}}]}

        http = FakeHttp({
            "https://files.example/files/llm_tools": spec("list_files"),
            "https://mcp.example/reports/llm_tools": spec("summary"),
            **replies,
        })
        patcher = patch.object(remote_modules, "_client", http)
        patcher.start()
        self.addCleanup(patcher.stop)
        return http

    def test_the_strategy_run_offers_the_remote_tools_and_sends_calls_to_their_hosts(self):
        http = self.serve_tool_lists()
        _, client = self.make_host(recalled={"strategies": [self.WITH_REMOTE], "count": 1})
        _, seen = self.run_strategy(client, tool_calls=[
            ("files_list_files", {"space": "workspace"}), ("reports_summary", {}), ("other_lookup", {"id": 1}),
        ])

        self.assertEqual(
            [name for name in seen["tools"] if not name.startswith("memory_")],
            ["demo_find_items", "files_list_files", "reports_summary"],
        )
        self.assertEqual(sorted(http.requests), [
            ("https://files.example/files/llm_tools", "Bearer t"), ("https://mcp.example/reports/llm_tools", "Bearer t"),
        ])
        self.assertEqual(FakeRemoteHost.calls, [
            ("https://files.example/files/mcp", "list_files", {"space": "workspace"}, "Bearer t"),
            ("https://mcp.example/reports/mcp", "summary", {}, "Bearer t"),
            ("https://mcp.example/other/mcp", "lookup", {"id": 1}, "Bearer t"),
        ])

    def test_a_remote_module_that_cannot_be_reached_is_left_out_and_the_run_goes_on(self):
        self.serve_tool_lists(**{"https://files.example/files/llm_tools": ConnectionError("refused")})
        _, client = self.make_host(recalled={"strategies": [self.WITH_REMOTE], "count": 1})
        with self.assertLogs("dynamic_mcp.remote_modules", "WARNING") as logs:
            reply, seen = self.run_strategy(client)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(
            [name for name in seen["tools"] if not name.startswith("memory_")], ["demo_find_items", "reports_summary"],
        )


class RunPromptRemoteToolsTests(unittest.TestCase):
    def test_run_prompt_adds_the_remote_tools_to_the_sub_agent_catalog(self):
        remote_modules.clear_cache()
        self.addCleanup(remote_modules.clear_cache)
        env = {"MCP_REMOTE_MODULES": "files=https://files.example", "MONGO_MCP_ROOT": "https://mcp.example"}
        http = FakeHttp({"https://files.example/files/llm_tools": {"tools": [{"toolSpec": {"name": "list_files"}}]}})
        catalogs = []

        class FakeAgent:
            def __init__(self, settings, mcp_call_fn, tool_catalog, save_fn=None):
                catalogs.append([spec["toolSpec"]["name"] for spec in tool_catalog])

            async def run(self, **kwargs):
                return {"response_text": "done"}

        with patch.dict(os.environ, env), patch.object(remote_modules, "_client", http), \
                patch("dynamic_mcp.agent.mcp_tools.PromptAgent", FakeAgent):
            server = make_default_server(modules=["memory", "agent"])
            server.store.check_authorization = lambda token: (True, dict(INVOKER))
            server._ping_config_db = lambda: None
            with TestClient(server.build_app()) as client:
                status, result = call_tool(client, "agent", "caller-jwt", "run_prompt", {
                    "prompt": "go", "agent_name": "a", "session_id": "s", "tool_names": [],
                })
        self.assertEqual(status, 200, result)
        self.assertIn("files_list_files", catalogs[0])
        self.assertEqual(http.requests, [("https://files.example/files/llm_tools", "Bearer caller-jwt")])

    def test_run_prompt_tells_its_caller_how_many_artifacts_were_kept_but_does_not_return_them(self):
        class FakeAgent:
            def __init__(self, settings, mcp_call_fn, tool_catalog, save_fn=None):
                pass

            async def run(self, **kwargs):
                return {"response_text": "done", "artifacts": [{"tool": "demo_map", "data": {"markers": [1, 2, 3]}}]}

        with patch.dict(os.environ, {"MONGO_MCP_ROOT": "https://mcp.example"}), \
                patch("dynamic_mcp.agent.mcp_tools.PromptAgent", FakeAgent):
            server = make_default_server(modules=["memory", "agent"])
            server.store.check_authorization = lambda token: (True, dict(INVOKER))
            server._ping_config_db = lambda: None
            with TestClient(server.build_app()) as client:
                status, result = call_tool(client, "agent", "caller-jwt", "run_prompt", {
                    "prompt": "go", "agent_name": "a", "session_id": "s", "tool_names": [],
                })
        self.assertEqual(status, 200, result)
        self.assertEqual(result, {"response_text": "done", "artifacts": {"count": 1, "saved_to": "llm_history"}})


if __name__ == "__main__":
    unittest.main()
