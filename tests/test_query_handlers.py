"""Query handlers and multi-step steps: config rules, the registry, and adding new ones."""

import copy
import json
import unittest
from typing import Optional

import fastmcp
from fastmcp import FastMCP

from dynamic_mcp.memory import register_memory_tools
from dynamic_mcp.tool_gate import ToolGateMiddleware
from dynamic_mcp.tools import HandlerRegistry, QueryHandler, QueryStep, builtin_registry, substitute_params
from dynamic_mcp.tools.multi_step import validate_function_config
from test_server_modules import DOMAIN_CONFIG, make_default_server

ROWS = [{"_id": "a", "body": "first"}, {"_id": "b", "body": "second"}]


class FakeMongo:
    """Stands in for the data-domain database: records each query and returns ROWS."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, method):
        async def query(*args, **kwargs):
            self.calls.append((method, args, kwargs))
            return copy.deepcopy(ROWS)
        return query


class FakeLLM:
    async def generate_embedding(self, text):
        return {"vector": [0.1], "embedding_model": "fake"}


async def mcp_call(mcp, tool, arguments):
    async with fastmcp.Client(mcp) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    return result.is_error, result.content[0].text


class LookupHandler(QueryHandler):
    name = "lookup"
    config_fields = ("key_field",)
    required_fields = {"key_field": "the field to match on"}
    hidden_fields = ("key_field",)

    async def run(self, key: str, collection: Optional[str] = None, key_field: Optional[str] = None) -> dict:
        """Report how the call was resolved."""
        return {"collection": collection, "key_field": key_field, "key": key}


class ConstantStep(QueryStep):
    uses = "constant"
    token_fields = ("value",)

    def validate(self, step, label):
        return [] if "value" in step else [f"step '{label}': constant step requires 'value'"]

    async def run(self, step, binds):
        return [{"value": substitute_params(step["value"], binds)}]


CONFIG = copy.deepcopy(DOMAIN_CONFIG)
CONFIG["tools"].update({
    "find_claim": {"handler": "lookup", "description": "Find a claim.", "collection": "claims",
                   "key_field": "claim_no"},
    "find_broken": {"handler": "lookup", "description": "No key_field.", "collection": "claims"},
    "upsert_document": {"description": "Upsert."},
    "set_status": {"handler": "custom_pipeline", "description": "Set.", "collection": "claims",
                   "operation": "update", "filter": {"_id": "{{id}}"},
                   "update": {"$set": {"status": "{{status}}"}},
                   "parameters": {"id": {"type": "str"}, "status": {"type": "str"}}},
    "fn_constant": {"handler": "multi_step", "description": "Constant.", "collection": "claims",
                    "parameters": {"v": {"type": "integer", "description": "Value.", "default": "4"}},
                    "steps": [{"name": "only", "uses": "constant", "value": "{{v}}"}]},
})


class RegistryTests(unittest.TestCase):
    def test_builtin_names(self):
        registry = builtin_registry()
        self.assertEqual(registry.handler_names(), [
            "custom_pipeline", "geospatial_search", "hybrid_search", "multi_step", "rerank_documents",
            "rerank_ids", "rerank_search", "text_search", "vector_rerank_search", "vector_search",
        ])
        self.assertEqual(registry.step_names(), [
            "aggregate", "geospatial_search", "hybrid_search", "rerank", "rerank_search",
            "text_search", "vector_rerank_search", "vector_search",
        ])
        self.assertIs(registry.handler("rerank_search"), registry.handler("vector_rerank_search"))

    def test_a_step_name_does_not_select_a_tool_handler(self):
        registry = builtin_registry()
        self.assertIsNone(registry.handler("aggregate"))
        self.assertIsNone(registry.step("custom_pipeline"))

    def test_taken_and_missing_names_are_rejected(self):
        registry = builtin_registry()

        class Clash(QueryHandler):
            name = "new_name"
            aliases = ("vector_search",)

        with self.assertRaisesRegex(ValueError, "handler 'vector_search' is already registered"):
            registry.add_handler(Clash())
        self.assertIsNone(registry.handler("new_name"))
        with self.assertRaisesRegex(ValueError, "step 'aggregate' is already registered"):
            registry.add_step(type("Again", (QueryStep,), {"uses": "aggregate"})())
        with self.assertRaisesRegex(ValueError, "must set a name"):
            HandlerRegistry().add_handler(QueryHandler())


class PrepareTests(unittest.TestCase):
    def prepare(self, cfg, kwargs=None, tool="tool"):
        handler = builtin_registry().handler(cfg["handler"])
        return handler.prepare(tool, cfg, dict(kwargs or {}))

    def test_config_values_win_over_the_caller(self):
        cfg = {"handler": "vector_search", "collection": "items", "index": "idx", "vector_path": "emb"}
        caller = {"query_text": "q", "index": "mine", "collection": "other", "projection": {"a": 1}}
        self.assertEqual(self.prepare(cfg, caller), {
            "query_text": "q", "index": "idx", "collection": "items", "vector_path": "emb",
            "projection": {"a": 1},
        })

    def test_missing_collection_is_rejected_except_for_rerank_documents(self):
        with self.assertRaisesRegex(ValueError, r"Tool 'tool' \(handler: 'text_search'\) has no valid 'collection'"):
            self.prepare({"handler": "text_search"})
        cfg = {"handler": "rerank_documents", "rerank_field": "body"}
        self.assertEqual(self.prepare(cfg), {"rerank_field": "body"})

    def test_required_field_error_names_the_configured_handler(self):
        cfg = {"handler": "rerank_search", "collection": "items"}
        with self.assertRaisesRegex(ValueError, r"\(handler: 'rerank_search'\) has no valid 'rerank_field'"):
            self.prepare(cfg, {"rerank_field": " "})

    def test_geospatial_takes_geo_field_from_location_field(self):
        cfg = {"handler": "geospatial_search", "collection": "places", "location_field": "loc"}
        handler = builtin_registry().handler("geospatial_search")
        self.assertEqual(self.prepare(cfg, {"geo_field": ""})["geo_field"], "loc")
        self.assertEqual(self.prepare(cfg, {"geo_field": "mine"})["geo_field"], "loc")
        unpinned = {"handler": "geospatial_search", "collection": "places"}
        self.assertEqual(self.prepare(unpinned, {"geo_field": "mine"})["geo_field"], "mine")
        self.assertEqual(handler.hidden_parameters(cfg), {"geo_field"})
        self.assertEqual(handler.hidden_parameters({"collection": "places"}), set())

    def test_custom_pipeline_config_overrides_the_caller(self):
        cfg = {
            "handler": "custom_pipeline", "collection": "items", "pipeline": [{"$match": {"n": "{{n}}"}}],
            "parameters": {"n": {"type": "integer", "default": "3"}, "status": {"type": "str"}},
        }
        caller = {
            "operation": "delete", "pipeline": [], "status": "open", "limit": 5,
            "collection": "other", "multi": True, "upsert": True, "filter": {"x": 1},
        }
        self.assertEqual(self.prepare(cfg, caller), {
            "collection": "items", "operation": "aggregate", "pipeline": cfg["pipeline"],
            "params": {"n": 3, "status": "open"}, "limit": 5,
        })
        self.assertEqual(
            builtin_registry().handler("custom_pipeline").hidden_parameters(cfg),
            {"collection", "operation", "pipeline", "filter", "update", "document", "upsert", "multi"},
        )

    def test_custom_pipeline_needs_its_collection_in_the_config(self):
        with self.assertRaisesRegex(ValueError, "has no valid 'collection' field in its config"):
            self.prepare({"handler": "custom_pipeline", "pipeline": []}, {"collection": "other"})

    def test_a_declared_parameter_may_share_a_name_with_a_config_field(self):
        cfg = {"handler": "custom_pipeline", "collection": "items",
               "pipeline": [{"$match": {"kind": "{{filter}}"}}], "parameters": {"filter": {"type": "str"}}}
        self.assertEqual(self.prepare(cfg, {"filter": "open"}), {
            "collection": "items", "operation": "aggregate", "pipeline": cfg["pipeline"],
            "params": {"filter": "open"},
        })

    def test_multi_step_chain_always_comes_from_the_config(self):
        cfg = {"handler": "multi_step", "steps": [{"name": "a"}], "output": "a",
               "parameters": {"q": {"type": "str"}}}
        caller = {"steps": [{"name": "caller"}], "output": "x", "q": "text", "collection": "other"}
        self.assertEqual(
            self.prepare(cfg, caller),
            {"steps": [{"name": "a"}], "output": "a", "params": {"q": "text"}},
        )


class MultiStepRunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.registry = builtin_registry()
        self.mongo = FakeMongo()
        self.registry.bind(self.mongo, FakeLLM())
        self.multi_step = self.registry.handler("multi_step")

    async def test_values_extracted_from_one_step_reach_the_next(self):
        steps = [
            {"name": "ranked", "uses": "vector_search", "index": "idx", "vector_path": "emb",
             "query_text": "{{q}}", "limit": "{{limit}}", "extract": {"ids": {"field": "_id"}}},
            {"name": "detail", "pipeline": [{"$match": {"_id": {"$in": "{{ids}}"}}}]},
        ]
        result = await self.multi_step.run(params={"q": "text", "limit": "7"}, steps=steps, collection="items")

        self.assertEqual(result["count"], 2)
        self.assertEqual(result["query_info"], {"steps": ["ranked", "detail"], "output": None})
        search, aggregate = self.mongo.calls
        self.assertEqual(search[:2], ("vector_search", ("items", [0.1], None, 7, 100)))
        self.assertEqual(
            aggregate[:2],
            ("agg_pipeline", ("items", [{"$match": {"_id": {"$in": ["a", "b"]}}}, {"$limit": 1000}])),
        )

    async def test_write_stage_in_a_step_is_refused_without_querying(self):
        result = await self.multi_step.run(
            steps=[{"name": "a", "pipeline": [{"$merge": {"into": "x"}}]}], collection="items",
        )
        self.assertEqual(result, {"error": "multi_step: step 'a' has write stage(s) ['$merge']"})
        self.assertEqual(self.mongo.calls, [])


class AddedHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = make_default_server(CONFIG)
        self.server.add_handler(LookupHandler())
        self.server.add_step(ConstantStep())
        self.server.build_app()
        self.query = self.server.modules["query"]

    async def call(self, tool, arguments):
        return await mcp_call(self.query.mcp, tool, arguments)

    async def test_added_handler_backs_a_configured_tool(self):
        async with fastmcp.Client(self.query.mcp) as client:
            schemas = {tool.name: tool.inputSchema for tool in await client.list_tools()}
        self.assertEqual(list(schemas["find_claim"]["properties"]), ["key"])

        is_error, text = await self.call("find_claim", {"key": "A1"})
        self.assertFalse(is_error)
        self.assertEqual(json.loads(text), {"collection": "claims", "key_field": "claim_no", "key": "A1"})
        self.assertEqual(
            await self.server.call_prefixed(None, "demo_find_claim", {"key": "A1"}),
            (True, {"collection": "claims", "key_field": "claim_no", "key": "A1"}),
        )

    async def test_tool_missing_a_required_config_field_is_refused(self):
        is_error, text = await self.call("find_broken", {"key": "A1"})
        self.assertTrue(is_error)
        self.assertIn("has no valid 'key_field' in its config", text)

    async def test_argument_errors_name_the_handler(self):
        is_error, text = await self.call("find_claim", {})
        self.assertTrue(is_error)
        self.assertIn("validation error for call[lookup]", text)

    async def test_added_step_runs_inside_a_multi_step_function(self):
        is_error, text = await self.call("fn_constant", {})
        self.assertFalse(is_error)
        self.assertEqual(json.loads(text)["results"], [{"value": 4}])

    async def test_function_validation_uses_the_registered_steps(self):
        steps = [{"name": "c", "uses": "constant", "value": "{{v}}"}, {"name": "d", "uses": "constant"}]
        function = {"parameters": {}, "steps": steps}

        errors, _ = validate_function_config(function, self.query.handlers)
        self.assertEqual(errors, [
            "step 'c': unresolved placeholders ['v'] (not a declared parameter or an earlier step's extract)",
            "step 'd': constant step requires 'value'",
        ])
        errors, _ = validate_function_config(function, builtin_registry())
        self.assertIn("step 'c': unsupported 'uses' 'constant'", errors[0])


class LiveConfigTests(unittest.IsolatedAsyncioTestCase):
    """The tool config changes while the host runs; each call uses the tool's current entry."""

    async def asyncSetUp(self):
        self.config = copy.deepcopy(CONFIG)
        self.server = make_default_server(self.config)
        self.server.add_handler(LookupHandler())
        self.server.build_app()
        self.query = self.server.modules["query"]

    async def key_field_used(self):
        """The key_field a find_claim call ran with: over MCP, then in-process."""
        _, text = await mcp_call(self.query.mcp, "find_claim", {"key": "A1"})
        _, in_process = await self.server.call_prefixed(None, "demo_find_claim", {"key": "A1"})
        return json.loads(text)["key_field"], in_process["key_field"]

    async def test_a_tool_added_after_startup_is_callable(self):
        self.config["tools"]["find_policy"] = {
            "handler": "lookup", "description": "Find a policy.", "collection": "policies", "key_field": "policy_no",
        }
        is_error, text = await mcp_call(self.query.mcp, "find_policy", {"key": "P1"})
        self.assertFalse(is_error)
        self.assertEqual(json.loads(text), {"collection": "policies", "key_field": "policy_no", "key": "P1"})

    async def test_a_changed_tool_runs_as_changed_on_the_next_call(self):
        self.assertEqual(await self.key_field_used(), ("claim_no", "claim_no"))
        self.config["tools"]["find_claim"]["key_field"] = "reference"
        self.assertEqual(await self.key_field_used(), ("reference", "reference"))

    async def test_a_removed_tool_is_refused_with_a_reply_that_names_the_endpoint(self):
        self.assertEqual(await self.key_field_used(), ("claim_no", "claim_no"))
        del self.config["tools"]["find_claim"]
        refusal = "Tool 'find_claim' is not available on the 'demo' endpoint"

        async with fastmcp.Client(self.query.mcp) as client:
            with self.assertRaisesRegex(Exception, refusal):
                await client.call_tool("find_claim", {"key": "A1"})
        handled, result = await self.server.call_prefixed(None, "demo_find_claim", {"key": "A1"})
        self.assertTrue(handled)
        self.assertIn(refusal, result["error"])


FORGED = {"token": "t", "client_id": "forged", "scopes": ["write", "delete"], "scope": ["write", "delete"],
          "claims": {"agent_name": "someone-else", "username": "someone-else"}}
READER = {"agent_name": "tester", "agent_key": "key-1", "scope": ["read"]}


class CallerSuppliedTokenTests(unittest.IsolatedAsyncioTestCase):
    """A 'token' argument sent by the caller must never stand in for the caller's real token."""

    async def asyncSetUp(self):
        self.server = make_default_server(CONFIG)
        self.server.build_app()
        self.query = self.server.modules["query"]
        self.mongo = FakeMongo()
        self.query.handlers.bind(self.mongo, FakeLLM())
        self.query.mongo_server.upsert_document = self.mongo.upsert_document

    async def test_it_cannot_grant_write_scope_over_mcp(self):
        writes = (
            ("set_status", {"params": {"id": "a", "status": "x"}}),
            ("upsert_document", {"collection": "items", "filter": {"a": 1}, "update": {"$set": {"a": 2}}}),
        )
        for tool, arguments in writes:
            with self.subTest(tool=tool):
                _, text = await mcp_call(self.query.mcp, tool, {**arguments, "token": FORGED})
                self.assertIn("Insufficient scope", text)
        self.assertEqual(self.mongo.calls, [])

    async def test_it_cannot_set_the_memory_identity_over_mcp(self):
        service = FakeMongo()
        memory = FastMCP("memory")
        dispatch = register_memory_tools(memory, None, None, None, service=service)
        memory.add_middleware(ToolGateMiddleware("memory", allowed=lambda name: name in dispatch))

        await mcp_call(memory, "intake", {"content": "x", "token": FORGED})

        stored = service.calls[0][2]
        self.assertIsNone(stored["agent_id"])
        self.assertIsNone(stored["username"])

    async def test_in_process_calls_use_the_callers_own_token(self):
        arguments = {"id": "a", "status": "x", "token": FORGED}
        _, result = await self.server.call_prefixed(READER, "demo_set_status", arguments)
        self.assertIn("Insufficient scope", result["error"])
        self.assertEqual(self.mongo.calls, [])

        seen = {}

        async def intake(content=None, token=None):
            seen["token"] = token
            return {}

        self.server.modules["memory"].dispatch["intake"] = intake
        await self.server.call_prefixed(READER, "memory_intake", {"content": "x", "token": FORGED})
        self.assertIs(seen["token"], READER)

    async def test_an_authorised_write_runs_exactly_as_the_config_defines_it(self):
        writer = {**READER, "scope": ["read", "write"]}
        arguments = {"id": "a", "status": "x", "multi": True, "upsert": True, "collection": "other"}

        handled, result = await self.server.call_prefixed(writer, "demo_set_status", arguments)

        self.assertEqual((handled, result["status"]), (True, "ok"))
        self.assertEqual(self.mongo.calls, [
            ("run_update", ("claims", {"_id": "a"}, {"$set": {"status": "x"}}), {"upsert": False, "multi": False}),
        ])


if __name__ == "__main__":
    unittest.main()
