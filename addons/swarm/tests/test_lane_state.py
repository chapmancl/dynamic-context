import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pymongo.errors import DuplicateKeyError

from dynamic_mcp_swarm import lane_state


class _FakeCollection:
    """A minimal stand-in for a Motor collection, enough for lane_state's calls."""

    def __init__(self):
        self.find_one = AsyncMock(return_value=None)
        self.insert_one = AsyncMock()
        self.find_one_and_update = AsyncMock(return_value=None)
        self.update_many = AsyncMock(return_value=SimpleNamespace(modified_count=0))
        self.create_index = AsyncMock()
        self._find_results = []

    def find(self, filter_):
        self.last_find_filter = filter_
        return _AsyncIter(self._find_results)


class _AsyncIter:
    def __init__(self, items):
        self._items = list(items)

    def sort(self, *args, **kwargs):
        return self

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


class SpecHashTests(unittest.TestCase):
    def test_depends_on_order_does_not_change_the_hash(self):
        self.assertEqual(
            lane_state.spec_hash("do the thing", ["B", "A"]),
            lane_state.spec_hash("do the thing", ["A", "B"]),
        )

    def test_a_different_spec_changes_the_hash(self):
        self.assertNotEqual(
            lane_state.spec_hash("do the thing", []),
            lane_state.spec_hash("do something else", []),
        )


class CreateLaneTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_brand_new_lane_is_inserted(self):
        collection = _FakeCollection()

        result = await lane_state.create_lane(
            collection, owner="alice", project="demo", run="coord1", lane="A2",
            memory_id="mem1", spec="do the thing", depends_on=[],
        )

        self.assertTrue(result["created"])
        self.assertIsNone(result["error"])
        collection.insert_one.assert_awaited_once()
        inserted = collection.insert_one.call_args.args[0]
        self.assertEqual(inserted["status"], "ready")
        self.assertEqual(inserted["memory_id"], "mem1")

    async def test_depends_on_starts_the_lane_blocked(self):
        collection = _FakeCollection()

        result = await lane_state.create_lane(
            collection, owner="alice", project="demo", run="coord1", lane="B1",
            memory_id="mem2", spec="needs A2", depends_on=["A2"],
        )

        self.assertEqual(result["doc"]["status"], "blocked_depends")
        self.assertEqual(result["doc"]["pending_deps"], ["A2"])

    async def test_a_lane_whose_dependency_already_finished_is_caught_up_at_creation(self):
        collection = _FakeCollection()
        collection._find_results = [{"lane": "A2", "status": "done"}]
        collection.find_one_and_update.return_value = {"status": "ready", "pending_deps": []}

        result = await lane_state.create_lane(
            collection, owner="alice", project="demo", run="coord1", lane="B1",
            memory_id="mem2", spec="needs A2", depends_on=["A2"],
        )

        self.assertEqual(result["doc"]["status"], "ready")
        filter_, update = collection.find_one_and_update.call_args.args
        self.assertEqual(filter_["status"], "blocked_depends")
        self.assertEqual(update["$set"]["pending_deps"], [])

    async def test_a_retry_with_the_same_spec_returns_the_existing_lane_unchanged(self):
        collection = _FakeCollection()
        existing = {"spec_hash": lane_state.spec_hash("do the thing", []), "status": "ready"}
        collection.find_one.return_value = existing

        result = await lane_state.create_lane(
            collection, owner="alice", project="demo", run="coord1", lane="A2",
            memory_id="mem1", spec="do the thing", depends_on=[],
        )

        self.assertFalse(result["created"])
        self.assertIsNone(result["error"])
        self.assertIs(result["doc"], existing)
        collection.insert_one.assert_not_awaited()

    async def test_the_same_key_with_a_different_spec_is_a_conflict(self):
        collection = _FakeCollection()
        collection.find_one.return_value = {"spec_hash": lane_state.spec_hash("old spec", [])}

        result = await lane_state.create_lane(
            collection, owner="alice", project="demo", run="coord1", lane="A2",
            memory_id="mem1", spec="new spec", depends_on=[],
        )

        self.assertIn("error", result)
        self.assertIn("conflict", result["error"])
        collection.insert_one.assert_not_awaited()

    async def test_a_genuine_race_falls_back_to_the_other_writer_s_document(self):
        collection = _FakeCollection()
        collection.insert_one.side_effect = DuplicateKeyError("dup")
        winner_doc = {"spec_hash": lane_state.spec_hash("do the thing", [])}
        # First find_one is the pre-check (sees nothing yet); second is the re-fetch after losing the race.
        collection.find_one.side_effect = [None, winner_doc]

        result = await lane_state.create_lane(
            collection, owner="alice", project="demo", run="coord1", lane="A2",
            memory_id="mem1", spec="do the thing", depends_on=[],
        )

        self.assertFalse(result["created"])
        self.assertIsNone(result["error"])
        self.assertIs(result["doc"], winner_doc)


class ReadAndUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_lane_does_not_need_project(self):
        collection = _FakeCollection()

        await lane_state.get_lane(collection, owner="alice", run="coord1", lane="A2")

        collection.find_one.assert_awaited_once_with({"owner": "alice", "run": "coord1", "lane": "A2"})

    async def test_list_lanes_filters_by_status_when_given(self):
        collection = _FakeCollection()
        collection._find_results = [{"lane": "A2"}]

        docs = await lane_state.list_lanes(collection, owner="alice", run="coord1", status="ready")

        self.assertEqual(collection.last_find_filter, {"owner": "alice", "run": "coord1", "status": "ready"})
        self.assertEqual(docs, [{"lane": "A2"}])

    async def test_update_lane_is_fenced_by_the_active_claim_and_sets_branch_and_event_together(self):
        collection = _FakeCollection()
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        collection.find_one_and_update.return_value = {"status": "claimed"}

        await lane_state.update_lane(
            collection, owner="alice", run="coord1", lane="A2", worker_id="worker-1", attempt=3,
            branch="lane/A2", event={"type": "progress"}, now=now,
        )

        filter_, update = collection.find_one_and_update.call_args.args
        self.assertEqual(filter_, {
            "owner": "alice", "run": "coord1", "lane": "A2", "status": "claimed",
            "worker_id": "worker-1", "attempt": 3, "lease_expires": {"$gt": now},
        })
        self.assertEqual(update["$set"], {"updated_at": now, "branch": "lane/A2"})
        self.assertEqual(update["$push"]["events"]["type"], "progress")
        self.assertEqual(update["$push"]["events"]["worker_id"], "worker-1")
        self.assertEqual(update["$push"]["events"]["attempt"], 3)

    async def test_update_lane_with_no_event_sends_no_push(self):
        collection = _FakeCollection()

        await lane_state.update_lane(
            collection, owner="alice", run="coord1", lane="A2", worker_id="worker-1", attempt=1, branch="b",
        )

        _, update = collection.find_one_and_update.call_args.args
        self.assertNotIn("$push", update)
        self.assertNotIn("status", update["$set"])


class DependencyFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_release_dependents_is_one_update_many_on_the_pending_deps_index(self):
        collection = _FakeCollection()
        collection.update_many.return_value = SimpleNamespace(modified_count=2)

        count = await lane_state.release_dependents(collection, owner="alice", run="coord1", lane="A2")

        self.assertEqual(count, 2)
        collection.update_many.assert_awaited_once()
        filter_, pipeline = collection.update_many.call_args.args
        self.assertEqual(
            filter_, {"owner": "alice", "run": "coord1", "status": "blocked_depends", "pending_deps": "A2"},
        )
        self.assertIsInstance(pipeline, list)

class ClaimLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_renews_only_the_matching_unexpired_attempt(self):
        collection = _FakeCollection()
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        collection.find_one_and_update.return_value = {"status": "claimed"}

        await lane_state.heartbeat_lane(
            collection, owner="alice", run="coord1", lane="A2",
            worker_id="worker-1", attempt=3, now=now,
        )

        filter_, update = collection.find_one_and_update.call_args.args
        self.assertEqual(filter_, {
            "owner": "alice", "run": "coord1", "lane": "A2", "status": "claimed",
            "worker_id": "worker-1", "attempt": 3, "lease_expires": {"$gt": now},
        })
        self.assertEqual(update["$set"]["lease_expires"], now + datetime.timedelta(seconds=lane_state.LEASE_SECONDS))
        self.assertNotIn("$push", update)

    async def test_complete_is_fenced_and_clears_the_lease(self):
        collection = _FakeCollection()
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        collection.find_one_and_update.return_value = {"status": "done"}

        await lane_state.complete_lane(
            collection, owner="alice", run="coord1", lane="A2",
            worker_id="worker-1", attempt=3, now=now,
        )

        filter_, update = collection.find_one_and_update.call_args.args
        self.assertEqual(filter_["attempt"], 3)
        self.assertEqual(filter_["worker_id"], "worker-1")
        self.assertEqual(filter_["lease_expires"], {"$gt": now})
        self.assertEqual(update["$set"]["status"], "done")
        self.assertIsNone(update["$set"]["lease_expires"])
        self.assertEqual(update["$push"]["events"]["type"], "completed")

    async def test_fail_is_fenced_and_one_atomic_pipeline_decides_retry_or_failure(self):
        collection = _FakeCollection()
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        collection.find_one_and_update.return_value = {"status": "ready"}

        await lane_state.fail_lane(
            collection, owner="alice", run="coord1", lane="A2",
            worker_id="worker-1", attempt=3, reason="tests failed", now=now,
        )

        filter_, pipeline = collection.find_one_and_update.call_args.args
        self.assertEqual(filter_["attempt"], 3)
        self.assertEqual(filter_["lease_expires"], {"$gt": now})
        self.assertIsInstance(pipeline, list)
        set_stage = pipeline[0]["$set"]
        self.assertEqual(set_stage["failure_reason"], "tests failed")
        self.assertIsNone(set_stage["lease_expires"])

    async def test_expire_lanes_is_one_update_many_without_regex_and_only_for_expired_claims(self):
        collection = _FakeCollection()
        now = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        collection.update_many.return_value = SimpleNamespace(modified_count=1)

        count = await lane_state.expire_lanes(collection, owner="alice", run="coord1", now=now)

        self.assertEqual(count, 1)
        filter_, update = collection.update_many.call_args.args
        self.assertEqual(
            {key: filter_[key] for key in ("owner", "run", "status", "lease_expires")},
            {"owner": "alice", "run": "coord1", "status": "claimed", "lease_expires": {"$lte": now}},
        )
        self.assertIn("$expr", filter_)
        self.assertEqual(update["$set"]["status"], "failed_max_retry")

    async def test_claim_sweeps_expired_lanes_before_taking_one(self):
        collection = _FakeCollection()

        await lane_state.claim_lane(collection, owner="alice", run="coord1", worker_id="w1")

        collection.update_many.assert_awaited_once()
        self.assertEqual(collection.update_many.call_args.args[1]["$set"]["status"], "failed_max_retry")

    async def test_retry_lane_reopens_both_failed_statuses_and_moves_the_attempt_floor(self):
        collection = _FakeCollection()

        await lane_state.retry_lane(collection, owner="alice", run="coord1", lane="A2")

        filter_, pipeline = collection.find_one_and_update.call_args.args
        self.assertEqual(filter_["status"], {"$in": ["failed", "failed_max_retry"]})
        self.assertEqual(pipeline[0]["$set"]["attempt_floor"], {"$ifNull": ["$attempt", 0]})

    def test_blocked_by_failed_walks_upstream_and_ignores_lanes_only_waiting(self):
        docs = [
            {"lane": "A", "status": "failed_max_retry", "pending_deps": []},
            {"lane": "B", "status": "blocked_depends", "pending_deps": ["A"]},
            {"lane": "C", "status": "blocked_depends", "pending_deps": ["B", "R"]},
            {"lane": "R", "status": "claimed", "pending_deps": []},
            {"lane": "W", "status": "blocked_depends", "pending_deps": ["R"]},
        ]

        self.assertEqual(lane_state.blocked_by_failed(docs), {"B": ["A"], "C": ["A"]})


if __name__ == "__main__":
    unittest.main()
