"""lane_state against a real MongoDB. Set MONGO_TEST_URL (for example mongodb://localhost:27017) to run.

The mocked tests cannot show that a claim is atomic or that the update pipeline means what
it says, so these run the real operations, including workers racing for one lane.
"""

import asyncio
import datetime
import os
import unittest
import uuid

from dynamic_mcp_swarm import lane_state

MONGO_TEST_URL = os.getenv("MONGO_TEST_URL")


@unittest.skipUnless(MONGO_TEST_URL, "MONGO_TEST_URL is not set")
class LaneStateMongoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from motor.motor_asyncio import AsyncIOMotorClient

        self.client = AsyncIOMotorClient(MONGO_TEST_URL)
        self.db_name = f"swarm_test_{uuid.uuid4().hex[:8]}"
        self.collection = self.client[self.db_name][lane_state.COLLECTION]
        await lane_state.ensure_indexes(self.collection)

    async def asyncTearDown(self):
        await self.client.drop_database(self.db_name)
        self.client.close()

    async def _lane(self, lane="A2", spec="do the thing", depends_on=None, run="run1"):
        return await lane_state.create_lane(
            self.collection, owner="alice", project="demo", run=run, lane=lane,
            memory_id=f"mem-{lane}", spec=spec, depends_on=depends_on or [],
        )

    async def test_concurrent_creates_of_one_lane_insert_exactly_one(self):
        results = await asyncio.gather(*[self._lane() for _ in range(10)])

        self.assertEqual(sum(1 for r in results if r["created"]), 1)
        self.assertTrue(all(r["error"] is None for r in results))
        self.assertEqual(await self.collection.count_documents({}), 1)

    async def test_the_same_key_with_a_different_spec_conflicts(self):
        await self._lane()

        result = await self._lane(spec="something else")

        self.assertIn("conflict", result["error"])

    async def test_racing_workers_claim_a_single_ready_lane_exactly_once(self):
        await self._lane()

        results = await asyncio.gather(*[
            lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id=f"w{i}", lane="A2")
            for i in range(10)
        ])

        winners = [r for r in results if r["claimed"]]
        self.assertEqual(len(winners), 1)
        stored = await self.collection.find_one({"lane": "A2"})
        self.assertEqual(stored["status"], "claimed")
        self.assertEqual(stored["attempt"], 1)
        self.assertEqual(stored["worker_id"], winners[0]["doc"]["worker_id"])
        self.assertEqual([e["type"] for e in stored["events"]], ["created", "claimed"])
        self.assertEqual(stored["events"][1]["attempt"], 1)

    async def test_workers_without_a_lane_id_each_get_a_different_lane(self):
        for name in ("A", "B", "C"):
            await self._lane(lane=name)

        results = await asyncio.gather(*[
            lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id=f"w{i}")
            for i in range(5)
        ])

        claimed = [r["doc"]["lane"] for r in results if r["claimed"]]
        self.assertEqual(sorted(claimed), ["A", "B", "C"])
        self.assertEqual(sum(1 for r in results if not r["claimed"]), 2)

    async def test_a_retry_by_the_holder_returns_its_claim_without_a_new_attempt(self):
        await self._lane()
        first = await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w1", lane="A2")

        again = await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w1")

        self.assertTrue(again["resumed"])
        self.assertEqual(again["doc"]["attempt"], first["doc"]["attempt"])
        self.assertEqual(await self.collection.count_documents({"attempt": 1}), 1)

    async def test_another_worker_is_refused_while_the_lease_is_live_with_a_reason(self):
        await self._lane()
        await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w1", lane="A2")

        result = await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w2", lane="A2")

        self.assertFalse(result["claimed"])
        self.assertIn("w1", result["reason"])

    async def test_an_expired_lease_can_be_taken_over_and_the_attempt_goes_up(self):
        await self._lane()
        t0 = datetime.datetime.now(datetime.timezone.utc)
        await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w1", lane="A2", now=t0)

        later = t0 + datetime.timedelta(seconds=lane_state.LEASE_SECONDS + 1)
        taken = await lane_state.claim_lane(
            self.collection, owner="alice", run="run1", worker_id="w2", lane="A2", now=later,
        )

        self.assertTrue(taken["claimed"])
        self.assertFalse(taken["resumed"])
        self.assertEqual(taken["doc"]["worker_id"], "w2")
        self.assertEqual(taken["doc"]["attempt"], 2)

    async def test_blocked_and_other_owners_lanes_are_not_claimable(self):
        await self._lane(lane="B1", depends_on=["A2"])
        await lane_state.create_lane(
            self.collection, owner="bob", project="demo", run="run1", lane="X1",
            memory_id="m", spec="s", depends_on=[],
        )

        blocked = await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w1", lane="B1")
        theirs = await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w1", lane="X1")

        self.assertFalse(blocked["claimed"])
        self.assertIn("blocked", blocked["reason"])
        self.assertFalse(theirs["claimed"])
        self.assertEqual(theirs["reason"], "lane not found")

    async def test_update_lane_applies_set_and_push_together(self):
        await self._lane()

        doc = await lane_state.update_lane(
            self.collection, owner="alice", run="run1", lane="A2",
            status="done", branch="lane/A2", event={"type": "done"},
        )

        self.assertEqual((doc["status"], doc["branch"]), ("done", "lane/A2"))
        self.assertEqual([e["type"] for e in doc["events"]], ["created", "done"])


if __name__ == "__main__":
    unittest.main()
