import unittest
from unittest.mock import AsyncMock, MagicMock

from pymongo.errors import DuplicateKeyError

from dynamic_mcp_swarm import lane_state


class _FakeCollection:
    """A minimal stand-in for a Motor collection, enough for lane_state's calls."""

    def __init__(self):
        self.find_one = AsyncMock(return_value=None)
        self.insert_one = AsyncMock()
        self.find_one_and_update = AsyncMock()
        self.create_index = AsyncMock()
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

        self.assertEqual(result["doc"]["status"], "blocked")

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

    async def test_update_lane_sets_and_pushes_in_one_call(self):
        collection = _FakeCollection()
        collection.find_one_and_update.return_value = {"status": "claimed"}

        await lane_state.update_lane(
            collection, owner="alice", run="coord1", lane="A2",
            status="claimed", worker_id="worker-1", event={"type": "claimed"},
        )

        filter_, update = collection.find_one_and_update.call_args.args
        self.assertEqual(filter_, {"owner": "alice", "run": "coord1", "lane": "A2"})
        self.assertEqual(update["$set"]["status"], "claimed")
        self.assertEqual(update["$set"]["worker_id"], "worker-1")
        self.assertEqual(update["$push"]["events"]["type"], "claimed")
        self.assertIn("at", update["$push"]["events"])

    async def test_update_lane_with_no_event_sends_no_push(self):
        collection = _FakeCollection()
        collection.find_one_and_update.return_value = {"status": "done"}

        await lane_state.update_lane(collection, owner="alice", run="coord1", lane="A2", status="done")

        _, update = collection.find_one_and_update.call_args.args
        self.assertNotIn("$push", update)


if __name__ == "__main__":
    unittest.main()
