import inspect
import unittest
from types import SimpleNamespace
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


ALICE = SimpleNamespace(claims={"agent_name": "agent-1", "username": "alice"})


def _coordinator_doc(owner="alice"):
    return {
        "memory_type": "task:coordinator", "session_id": "sess-1",
        "payload": {"owner": owner, "project": "demo"},
    }


def _lane_doc(owner="alice", events=None):
    return {
        "memory_type": "task:lane", "importance": 0.7, "decay_rate": 0.02,
        "payload": {"owner": owner, "lane_id": "A2", "status": "ready", "events": events or []},
    }


class LaneToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = _build_module()
        self.call = self.module.server.call_prefixed

    async def test_records_are_user_scoped_and_stamped_with_the_verified_owner(self):
        self.call.return_value = (True, {"id": "coord1"})

        await self.module.dispatch["coordinator_create"](project="demo", token=ALICE)

        _, toolname, kwargs = self.call.call_args.args
        self.assertEqual(toolname, "memory_intake")
        self.assertEqual(kwargs["scope"], 30)
        self.assertEqual(kwargs["username"], "alice")
        self.assertEqual(kwargs["payload"]["owner"], "alice")
        self.assertTrue(kwargs["session_id"].startswith("alice:demo:"))

    async def test_the_caller_cannot_choose_owner_or_scope(self):
        for name in ("coordinator_create", "lane_create", "lane_update"):
            params = inspect.signature(self.module.dispatch[name]).parameters
            self.assertNotIn("owner", params, name)
            self.assertNotIn("scope", params, name)
            self.assertNotIn("username", params, name)

    async def test_owner_falls_back_to_the_agent_name_and_reads_a_dict_token(self):
        self.call.return_value = (True, {"results": []})

        await self.module.dispatch["coordinator_list"](token={"agent_name": "agent-9"})

        _, _, kwargs = self.call.call_args.args
        self.assertEqual(kwargs["filter"]["payload.owner"], "agent-9")

    async def test_no_identity_is_refused_without_calling_memory(self):
        result = await self.module.dispatch["coordinator_create"](project="demo", token=SimpleNamespace(claims={}))

        self.assertIn("error", result)
        self.call.assert_not_called()

    async def test_lane_create_inherits_the_session_and_project_from_the_coordinator(self):
        self.call.side_effect = [(True, {"results": [_coordinator_doc()]}), (True, {"id": "lane1"})]

        await self.module.dispatch["lane_create"](
            coordinator_id="coord1", lane_id="B1", spec="Needs A2", depends_on=["A2"], token=ALICE,
        )

        _, toolname, kwargs = self.call.call_args_list[1].args
        self.assertEqual(toolname, "memory_intake")
        self.assertEqual(kwargs["scope"], 30)
        self.assertEqual(kwargs["session_id"], "sess-1")
        self.assertEqual(kwargs["payload"]["owner"], "alice")
        self.assertEqual(kwargs["payload"]["project"], "demo")
        self.assertEqual(kwargs["payload"]["status"], "blocked")

    async def test_lane_create_refuses_another_users_coordinator(self):
        self.call.return_value = (True, {"results": [_coordinator_doc(owner="bob")]})

        result = await self.module.dispatch["lane_create"](
            coordinator_id="coord1", lane_id="A2", spec="x", token=ALICE,
        )

        self.assertIn("error", result)
        self.assertEqual(self.call.call_count, 1)

    async def test_lane_list_only_asks_for_the_callers_own_lanes(self):
        self.call.return_value = (True, {"results": []})

        await self.module.dispatch["lane_list"](coordinator_id="coord1", status="ready", token=ALICE)

        _, toolname, kwargs = self.call.call_args.args
        self.assertEqual(toolname, "memory_query")
        self.assertEqual(
            kwargs["filter"],
            {
                "memory_type": "task:lane", "payload.owner": "alice",
                "payload.coordinator_memory_id": "coord1", "payload.status": "ready",
            },
        )

    async def test_lane_update_keeps_memory_type_and_scores_and_appends_the_event(self):
        self.call.side_effect = [
            (True, {"results": [_lane_doc(events=[{"type": "created", "at": "t0"}])]}),
            (True, {"id": "lane1", "updated": True}),
        ]

        await self.module.dispatch["lane_update"](
            memory_id="lane1", status="claimed", event={"type": "claimed"}, token=ALICE,
        )

        _, toolname, kwargs = self.call.call_args_list[1].args
        self.assertEqual(toolname, "memory_intake")
        self.assertEqual(kwargs["_id"], "lane1")
        self.assertEqual(kwargs["memory_type"], "task:lane")
        self.assertEqual((kwargs["importance"], kwargs["decay_rate"]), (0.7, 0.02))
        self.assertEqual(kwargs["payload"]["owner"], "alice")
        self.assertEqual(kwargs["payload"]["status"], "claimed")
        self.assertEqual([e["type"] for e in kwargs["payload"]["events"]], ["created", "claimed"])

    async def test_lane_update_refuses_another_users_lane_and_a_missing_one(self):
        self.call.return_value = (True, {"results": [_lane_doc(owner="bob")]})
        self.assertIn("error", await self.module.dispatch["lane_update"](memory_id="l", status="done", token=ALICE))

        self.call.return_value = (True, {"results": []})
        self.assertIn("error", await self.module.dispatch["lane_update"](memory_id="l", status="done", token=ALICE))

        self.assertEqual(self.call.call_count, 2)  # lookups only, never a write

    async def test_memory_module_not_enabled_reports_a_clear_error(self):
        self.call.return_value = (False, None)

        result = await self.module.dispatch["coordinator_create"](project="demo", token=ALICE)

        self.assertIn("memory_intake", result["error"])


if __name__ == "__main__":
    unittest.main()
