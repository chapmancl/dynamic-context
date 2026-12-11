import unittest
from unittest.mock import AsyncMock, MagicMock

from dynamic_mcp_swarm.module import SwarmModule
from fastmcp import FastMCP


class _FakeServer:
    def __init__(self):
        self.call_prefixed = AsyncMock()


class _FakeCollection:
    """A minimal stand-in for a Motor collection, enough for lane_state's calls."""

    def __init__(self):
        self.find_one = AsyncMock(return_value=None)
        self.insert_one = AsyncMock()
        self.find_one_and_update = AsyncMock()
        self._find_results = []

    def find(self, filter_):
        self.last_find_filter = filter_
        cursor = MagicMock()
        cursor.sort.return_value = _AsyncIter(self._find_results)
        return cursor


class _AsyncIter:
    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


def _build_module() -> SwarmModule:
    """A SwarmModule with tools registered but no running FastMCP app, real server or real MongoDB."""
    module = SwarmModule()
    module.server = _FakeServer()
    module.mcp = FastMCP("swarm-test")
    module.register_tools()
    module._collection = _FakeCollection()
    module.lane_state_collection = lambda: module._collection
    return module


ALICE = {"agent_name": "agent-1", "username": "alice"}


def _coordinator_doc(owner="alice", session_id="sess-1"):
    return {
        "memory_type": "task:coordinator", "session_id": session_id,
        "payload": {"owner": owner, "project": "demo"},
    }


class CoordinatorToolsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = _build_module()
        self.call = self.module.server.call_prefixed

    async def test_coordinator_create_is_user_scoped_and_stamped_with_the_verified_owner(self):
        self.call.return_value = (True, {"id": "coord1"})

        await self.module.dispatch["coordinator_create"](project="demo", token=ALICE)

        _, toolname, kwargs = self.call.call_args.args
        self.assertEqual(toolname, "memory_intake")
        self.assertEqual(kwargs["scope"], 30)
        self.assertEqual(kwargs["username"], "alice")
        self.assertEqual(kwargs["payload"]["owner"], "alice")

    async def test_no_identity_is_refused_without_calling_memory(self):
        result = await self.module.dispatch["coordinator_create"](project="demo", token={})

        self.assertIn("error", result)
        self.call.assert_not_called()

    async def test_memory_module_not_enabled_reports_a_clear_error(self):
        self.call.return_value = (False, None)

        result = await self.module.dispatch["coordinator_create"](project="demo", token=ALICE)

        self.assertIn("memory_intake", result["error"])


class LaneCreateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = _build_module()
        self.call = self.module.server.call_prefixed
        self.collection = self.module._collection

    async def test_a_new_lane_writes_the_plan_to_memory_and_the_state_to_mongo(self):
        self.call.side_effect = [
            (True, {"results": [_coordinator_doc()]}),  # coordinator lookup
            (True, {"id": "mem1"}),  # memory_intake for the plan
        ]

        result = await self.module.dispatch["lane_create"](
            coordinator_id="coord1", lane_id="B1", spec="Needs A2", depends_on=["A2"], token=ALICE,
        )

        self.assertTrue(result["created"])
        self.assertEqual(result["memory_id"], "mem1")
        _, toolname, kwargs = self.call.call_args_list[1].args
        self.assertEqual(toolname, "memory_intake")
        self.assertEqual(kwargs["scope"], 30)
        self.assertEqual(kwargs["session_id"], "sess-1")
        self.assertEqual(kwargs["payload"]["owner"], "alice")
        self.assertEqual(kwargs["payload"]["project"], "demo")
        self.assertNotIn("status", kwargs["payload"])  # status now lives only in swarm_lane_state
        self.collection.insert_one.assert_awaited_once()
        self.assertEqual(self.collection.insert_one.call_args.args[0]["status"], "blocked")

    async def test_a_retry_is_idempotent_and_never_calls_memory_intake(self):
        from dynamic_mcp_swarm import lane_state

        self.collection.find_one.return_value = {
            "spec_hash": lane_state.spec_hash("do the thing", []), "status": "ready", "memory_id": "mem1",
        }
        self.call.return_value = (True, {"results": [_coordinator_doc()]})

        result = await self.module.dispatch["lane_create"](
            coordinator_id="coord1", lane_id="A2", spec="do the thing", token=ALICE,
        )

        self.assertFalse(result["created"])
        self.assertEqual(self.call.call_count, 1)  # the coordinator lookup only, no intake

    async def test_a_conflicting_retry_is_rejected_and_never_calls_memory_intake(self):
        from dynamic_mcp_swarm import lane_state

        self.collection.find_one.return_value = {"spec_hash": lane_state.spec_hash("old spec", [])}
        self.call.return_value = (True, {"results": [_coordinator_doc()]})

        result = await self.module.dispatch["lane_create"](
            coordinator_id="coord1", lane_id="A2", spec="new spec", token=ALICE,
        )

        self.assertIn("conflict", result["error"])
        self.assertEqual(self.call.call_count, 1)

    async def test_lane_create_refuses_another_users_coordinator(self):
        self.call.return_value = (True, {"results": [_coordinator_doc(owner="bob")]})

        result = await self.module.dispatch["lane_create"](
            coordinator_id="coord1", lane_id="A2", spec="x", token=ALICE,
        )

        self.assertIn("error", result)
        self.collection.insert_one.assert_not_awaited()


class LaneReadAndUpdateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = _build_module()
        self.collection = self.module._collection

    async def test_lane_get_filters_by_owner(self):
        self.collection.find_one.return_value = {"lane": "A2", "status": "ready"}

        result = await self.module.dispatch["lane_get"](coordinator_id="coord1", lane_id="A2", token=ALICE)

        self.collection.find_one.assert_awaited_once_with({"owner": "alice", "run": "coord1", "lane": "A2"})
        self.assertEqual(result["lane_state"]["status"], "ready")

    async def test_lane_get_missing_lane_is_an_error(self):
        self.collection.find_one.return_value = None

        result = await self.module.dispatch["lane_get"](coordinator_id="coord1", lane_id="A2", token=ALICE)

        self.assertIn("error", result)

    async def test_lane_list_filters_by_owner_run_and_status(self):
        self.collection._find_results = [{"lane": "A2"}]

        await self.module.dispatch["lane_list"](coordinator_id="coord1", status="ready", token=ALICE)

        self.assertEqual(
            self.collection.last_find_filter, {"owner": "alice", "run": "coord1", "status": "ready"},
        )

    async def test_lane_update_is_scoped_to_the_callers_owner(self):
        self.collection.find_one_and_update.return_value = {"status": "claimed"}

        await self.module.dispatch["lane_update"](
            coordinator_id="coord1", lane_id="A2", status="claimed",
            event={"type": "claimed"}, token=ALICE,
        )

        filter_, update = self.collection.find_one_and_update.call_args.args
        self.assertEqual(filter_, {"owner": "alice", "run": "coord1", "lane": "A2"})
        self.assertEqual(update["$set"]["status"], "claimed")
        self.assertEqual(update["$push"]["events"]["type"], "claimed")

    async def test_lane_update_on_a_missing_lane_is_an_error(self):
        self.collection.find_one_and_update.return_value = None

        result = await self.module.dispatch["lane_update"](coordinator_id="coord1", lane_id="A2", status="done", token=ALICE)

        self.assertIn("error", result)


class ClaimToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = _build_module()
        self.call = self.module.server.call_prefixed
        self.collection = self.module._collection

    async def test_a_claim_returns_the_attempt_and_the_plan_from_memory(self):
        self.collection.find_one.return_value = None  # no live claim of its own yet
        self.collection.find_one_and_update.return_value = {
            "_id": "x", "lane": "A2", "status": "claimed", "worker_id": "w1", "attempt": 1, "memory_id": "mem1",
        }
        self.call.return_value = (True, {"results": [{
            "memory_type": "task:lane", "payload": {"owner": "alice", "spec": "do it", "depends_on": ["A1"]},
        }]})

        result = await self.module.dispatch["claim"](coordinator_id="coord1", worker_id="w1", token=ALICE)

        self.assertTrue(result["claimed"])
        self.assertEqual(result["lane_state"]["attempt"], 1)
        self.assertNotIn("_id", result["lane_state"])
        self.assertEqual(result["plan"], {"spec": "do it", "depends_on": ["A1"]})
        _, toolname, kwargs = self.call.call_args.args
        self.assertEqual((toolname, kwargs["ids"]), ("memory_query", ["mem1"]))
        claim_filter = self.collection.find_one_and_update.call_args.args[0]
        self.assertEqual((claim_filter["owner"], claim_filter["run"]), ("alice", "coord1"))

    async def test_losing_the_race_reports_not_claimed_with_a_reason(self):
        self.collection.find_one.return_value = None
        self.collection.find_one_and_update.return_value = None

        result = await self.module.dispatch["claim"](coordinator_id="coord1", worker_id="w2", token=ALICE)

        self.assertEqual(result["claimed"], False)
        self.assertIn("ready", result["reason"])
        self.call.assert_not_called()

    async def test_a_claim_with_no_identity_is_refused(self):
        result = await self.module.dispatch["claim"](coordinator_id="coord1", worker_id="w1", token={})

        self.assertIn("error", result)
        self.collection.find_one_and_update.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
