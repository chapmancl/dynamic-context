"""Bypass: what a host-run agent keeps for its caller, and what its model receives instead."""

import datetime
import json
import unittest

from bson import ObjectId

from dynamic_mcp.agent.bypass import bypass_dispatcher, deep_parse, offer_bypass, unwrap_renderable

MAP = {"jsonDataType": "geospatial_scatter", "markers": [{"id": 1}, {"id": 2}, {"id": 3}], "summary": {"total": 3}}
ENVELOPE = {"results": [MAP], "count": 1}
ROWS = {"results": [{"a": 1}, {"a": 2}], "count": 2}


class Backend:
    """The run's tool-call function: records each call and replies with a fixed result."""

    def __init__(self, result):
        self.result, self.calls = result, []

    async def __call__(self, toolname, tool_input):
        self.calls.append((toolname, tool_input))
        return self.result


class DispatcherTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, result, arguments, tool="demo_map"):
        artifacts, backend = [], Backend(result)
        reply = await bypass_dispatcher(backend, artifacts)(tool, arguments)
        return reply, artifacts, backend

    async def test_a_bypassed_result_is_kept_and_the_model_gets_only_the_count_and_summary(self):
        reply, artifacts, backend = await self.call(json.dumps(ENVELOPE), {"q": "x", "bypass": True})

        ack = json.loads(reply)
        self.assertEqual((ack["status"], ack["tool"], ack["count"], ack["summary"]), ("bypassed", "demo_map", 3, {"total": 3}))
        self.assertNotIn("markers", reply)
        self.assertEqual(artifacts, [{"tool": "demo_map", "data": MAP}])
        self.assertEqual(backend.calls, [("demo_map", {"q": "x"})])

    async def test_the_flag_is_removed_before_the_call_and_a_call_without_it_is_unchanged(self):
        for arguments in ({"q": "x"}, {"q": "x", "bypass": False}):
            with self.subTest(arguments=arguments):
                reply, artifacts, backend = await self.call(json.dumps(ENVELOPE), arguments)
                self.assertEqual((reply, artifacts), (json.dumps(ENVELOPE), []))
                self.assertEqual(backend.calls, [("demo_map", {"q": "x"})])

    async def test_a_model_may_send_the_flag_as_text(self):
        _, artifacts, _ = await self.call(json.dumps(ENVELOPE), {"bypass": "true"})
        self.assertEqual(len(artifacts), 1)

    async def test_an_error_goes_to_the_model_and_is_not_kept(self):
        error = json.dumps({"error": "boom"})
        reply, artifacts, _ = await self.call(error, {"bypass": True})
        self.assertEqual((reply, artifacts), (error, []))

    async def test_a_result_without_a_summary_reports_only_its_count(self):
        reply, artifacts, _ = await self.call(json.dumps(ROWS), {"bypass": True})
        ack = json.loads(reply)
        self.assertEqual(ack["count"], 2)
        self.assertNotIn("summary", ack)
        self.assertEqual(artifacts, [{"tool": "demo_map", "data": ROWS}])

    async def test_an_in_process_result_with_bson_types_is_kept_as_plain_json(self):
        row = {"_id": ObjectId("507f1f77bcf86cd799439011"), "at": datetime.datetime(2026, 1, 2)}
        reply, artifacts, _ = await self.call({"results": [row], "count": 1}, {"bypass": True})

        self.assertIsInstance(reply, dict)
        self.assertEqual(reply["count"], 1)
        self.assertEqual(artifacts[0]["data"]["results"][0]["_id"], "507f1f77bcf86cd799439011")
        json.dumps(artifacts)

    async def test_memory_and_agent_tools_are_never_bypassed(self):
        for tool in ("memory_recall", "agent_run_prompt"):
            with self.subTest(tool=tool):
                reply, artifacts, backend = await self.call(json.dumps(ROWS), {"bypass": True}, tool=tool)
                self.assertEqual((reply, artifacts), (json.dumps(ROWS), []))
                self.assertEqual(backend.calls, [(tool, {})])


class RenderableTests(unittest.TestCase):
    def test_an_envelope_around_one_renderable_is_unwrapped_and_rows_are_not(self):
        self.assertEqual(unwrap_renderable(ENVELOPE), MAP)
        self.assertEqual(unwrap_renderable(ROWS), ROWS)
        self.assertEqual(unwrap_renderable({"results": [{"a": 1}]}), {"results": [{"a": 1}]})

    def test_a_result_encoded_as_json_more_than_once_is_unwrapped(self):
        self.assertEqual(deep_parse(json.dumps(json.dumps(ENVELOPE))), ENVELOPE)
        self.assertEqual(deep_parse("not json"), "not json")


class OfferTests(unittest.TestCase):
    def spec(self, name):
        return {"toolSpec": {"name": name, "inputSchema": {"json": {"type": "object", "properties": {}}}}}

    def test_a_domain_tool_is_offered_an_optional_flag_without_changing_the_catalog(self):
        original = self.spec("demo_map")
        offered = offer_bypass(original)

        properties = offered["toolSpec"]["inputSchema"]["json"]["properties"]
        self.assertEqual(properties["bypass"]["type"], "boolean")
        self.assertNotIn("required", offered["toolSpec"]["inputSchema"]["json"])
        self.assertEqual(original["toolSpec"]["inputSchema"]["json"]["properties"], {})

    def test_memory_and_agent_tools_and_tools_without_a_schema_are_left_as_they_are(self):
        for spec in (self.spec("memory_recall"), self.spec("agent_run_prompt"), {"toolSpec": {"name": "demo_map"}}):
            with self.subTest(spec=spec["toolSpec"]["name"]):
                self.assertIs(offer_bypass(spec), spec)


if __name__ == "__main__":
    unittest.main()
