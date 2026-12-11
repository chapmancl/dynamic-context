import unittest
from unittest.mock import AsyncMock

from dynamic_mcp_swarm.module import SwarmModule
from fastmcp import FastMCP


class _FakeServer:
    def __init__(self):
        self.call_prefixed = AsyncMock()


def _build_module() -> SwarmModule:
    """A SwarmModule with tools registered but no running FastMCP app or real server."""
    module = SwarmModule()
    module.server = _FakeServer()
    module.mcp = FastMCP("swarm-test")
    module.register_tools()
    return module


FAKE_TOKEN = object()


class LaneToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = _build_module()

    async def test_coordinator_create_calls_memory_intake_with_shared_scope(self):
        self.module.server.call_prefixed.return_value = (True, {"id": "coord1"})

        result = await self.module.dispatch["coordinator_create"](project="demo", token=FAKE_TOKEN)

        self.assertEqual(result, {"id": "coord1"})
        token, toolname, kwargs = self.module.server.call_prefixed.call_args.args
        self.assertIs(token, FAKE_TOKEN)
        self.assertEqual(toolname, "memory_intake")
        self.assertEqual(kwargs["memory_type"], "task:coordinator")
        self.assertEqual(kwargs["scope"], 0)
        self.assertEqual(kwargs["payload"]["project"], "demo")
        self.assertEqual(kwargs["payload"]["status"], "running")

    async def test_lane_create_without_deps_is_ready(self):
        self.module.server.call_prefixed.return_value = (True, {"id": "lane1"})

        await self.module.dispatch["lane_create"](
            coordinator_id="coord1", lane_id="A2", spec="Do the thing", token=FAKE_TOKEN,
        )

        _, toolname, kwargs = self.module.server.call_prefixed.call_args.args
        self.assertEqual(toolname, "memory_intake")
        self.assertEqual(kwargs["memory_type"], "task:lane")
        self.assertEqual(kwargs["payload"]["status"], "ready")
        self.assertEqual(kwargs["payload"]["depends_on"], [])
        self.assertEqual(kwargs["related_docs"], [{"id": "coord1", "relation": "lane_of", "explicit": True}])

    async def test_lane_create_with_deps_is_blocked(self):
        self.module.server.call_prefixed.return_value = (True, {"id": "lane2"})

        await self.module.dispatch["lane_create"](
            coordinator_id="coord1", lane_id="B1", spec="Needs A2 first",
            depends_on=["A2"], token=FAKE_TOKEN,
        )

        _, _, kwargs = self.module.server.call_prefixed.call_args.args
        self.assertEqual(kwargs["payload"]["status"], "blocked")
        self.assertEqual(kwargs["payload"]["depends_on"], ["A2"])

    async def test_lane_list_filters_by_coordinator_and_status(self):
        self.module.server.call_prefixed.return_value = (True, {"results": []})

        await self.module.dispatch["lane_list"](coordinator_id="coord1", status="ready", token=FAKE_TOKEN)

        _, toolname, kwargs = self.module.server.call_prefixed.call_args.args
        self.assertEqual(toolname, "memory_query")
        self.assertEqual(
            kwargs["filter"],
            {"memory_type": "task:lane", "payload.coordinator_memory_id": "coord1", "payload.status": "ready"},
        )

    async def test_lane_update_merges_payload_and_appends_event(self):
        existing_doc = {
            "id": "lane1",
            "payload": {
                "coordinator_memory_id": "coord1", "lane_id": "A2", "status": "ready",
                "worker_id": None, "events": [{"type": "created", "at": "t0"}],
            },
        }
        self.module.server.call_prefixed.side_effect = [
            (True, {"results": [existing_doc]}),  # the lookup inside lane_update
            (True, {"id": "lane1", "updated": True}),  # the intake write
        ]

        result = await self.module.dispatch["lane_update"](
            memory_id="lane1", status="claimed", worker_id="worker-1",
            event={"type": "claimed", "by": "worker-1"}, token=FAKE_TOKEN,
        )

        self.assertEqual(result, {"id": "lane1", "updated": True})
        self.assertEqual(self.module.server.call_prefixed.call_count, 2)
        _, toolname, kwargs = self.module.server.call_prefixed.call_args_list[1].args
        self.assertEqual(toolname, "memory_intake")
        self.assertEqual(kwargs["_id"], "lane1")
        self.assertEqual(kwargs["payload"]["status"], "claimed")
        self.assertEqual(kwargs["payload"]["worker_id"], "worker-1")
        self.assertEqual(len(kwargs["payload"]["events"]), 2)
        self.assertEqual(kwargs["payload"]["events"][1]["type"], "claimed")
        self.assertEqual(kwargs["payload"]["events"][1]["by"], "worker-1")

    async def test_lane_update_missing_lane_returns_error(self):
        self.module.server.call_prefixed.return_value = (True, {"results": []})

        result = await self.module.dispatch["lane_update"](memory_id="missing", status="done", token=FAKE_TOKEN)

        self.assertIn("error", result)
        self.assertEqual(self.module.server.call_prefixed.call_count, 1)

    async def test_memory_module_not_enabled_reports_clear_error(self):
        self.module.server.call_prefixed.return_value = (False, None)

        result = await self.module.dispatch["coordinator_create"](project="demo", token=FAKE_TOKEN)

        self.assertIn("error", result)
        self.assertIn("memory_intake", result["error"])


if __name__ == "__main__":
    unittest.main()
