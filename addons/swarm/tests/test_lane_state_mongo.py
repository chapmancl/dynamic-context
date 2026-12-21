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

    async def test_complete_releases_a_diamond_only_when_every_dependency_is_done(self):
        await self._lane(lane="A")
        await self._lane(lane="B")
        await self._lane(lane="C", depends_on=["A", "B"])
        t0 = datetime.datetime.now(datetime.timezone.utc)
        for name in ("A", "B"):
            claim = await lane_state.claim_lane(
                self.collection, owner="alice", run="run1", worker_id="w1", lane=name, now=t0,
            )
            await lane_state.complete_lane(
                self.collection, owner="alice", run="run1", lane=name, worker_id="w1",
                attempt=claim["doc"]["attempt"], now=t0,
            )
            await lane_state.release_dependents(self.collection, owner="alice", run="run1", lane=name, now=t0)
            c = await self.collection.find_one({"lane": "C"})
            if name == "A":
                self.assertEqual((c["status"], c["pending_deps"]), ("blocked_depends", ["B"]))

        self.assertEqual((c["status"], c["pending_deps"]), ("ready", []))
        self.assertEqual(
            [e["type"] for e in c["events"]], ["created", "dependency_done", "dependency_done", "ready"],
        )
        taken = await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w2")
        self.assertEqual(taken["doc"]["lane"], "C")

    async def test_a_lane_created_after_its_dependency_finished_is_ready(self):
        await self._lane(lane="A")
        claim = await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w1", lane="A")
        await lane_state.complete_lane(
            self.collection, owner="alice", run="run1", lane="A", worker_id="w1", attempt=claim["doc"]["attempt"],
        )

        late = await self._lane(lane="B", depends_on=["A"])

        self.assertEqual((late["doc"]["status"], late["doc"]["pending_deps"]), ("ready", []))

    async def test_update_lane_needs_the_live_claim_and_never_changes_status(self):
        await self._lane()
        t0 = datetime.datetime.now(datetime.timezone.utc)
        first = await lane_state.claim_lane(
            self.collection, owner="alice", run="run1", worker_id="w1", lane="A2", now=t0,
        )
        attempt = first["doc"]["attempt"]

        doc = await lane_state.update_lane(
            self.collection, owner="alice", run="run1", lane="A2", worker_id="w1", attempt=attempt,
            branch="lane/A2", event={"type": "progress"}, now=t0,
        )
        wrong_worker = await lane_state.update_lane(
            self.collection, owner="alice", run="run1", lane="A2", worker_id="w2", attempt=attempt, branch="x", now=t0,
        )
        after_expiry = await lane_state.update_lane(
            self.collection, owner="alice", run="run1", lane="A2", worker_id="w1", attempt=attempt, branch="x",
            now=t0 + datetime.timedelta(seconds=lane_state.LEASE_SECONDS + 1),
        )

        self.assertEqual((doc["status"], doc["worker_id"], doc["branch"]), ("claimed", "w1", "lane/A2"))
        self.assertEqual([e["type"] for e in doc["events"]], ["created", "claimed", "progress"])
        self.assertIsNone(wrong_worker)
        self.assertIsNone(after_expiry)
        self.assertEqual((await self.collection.find_one({"lane": "A2"}))["branch"], "lane/A2")

    async def test_heartbeat_renews_a_live_claim_and_rejects_a_superseded_attempt(self):
        await self._lane()
        t0 = datetime.datetime.now(datetime.timezone.utc)
        first = await lane_state.claim_lane(
            self.collection, owner="alice", run="run1", worker_id="w1", lane="A2", now=t0,
        )
        renewed = await lane_state.heartbeat_lane(
            self.collection, owner="alice", run="run1", lane="A2",
            worker_id="w1", attempt=first["doc"]["attempt"],
            now=t0 + datetime.timedelta(seconds=30),
        )
        expected = t0 + datetime.timedelta(seconds=30 + lane_state.LEASE_SECONDS)
        # MongoDB stores milliseconds and returns naive UTC datetimes.
        actual = renewed["lease_expires"].replace(tzinfo=datetime.timezone.utc)
        self.assertLess(abs(actual - expected), datetime.timedelta(milliseconds=1))

        takeover_time = t0 + datetime.timedelta(seconds=lane_state.LEASE_SECONDS + 31)
        second = await lane_state.claim_lane(
            self.collection, owner="alice", run="run1", worker_id="w2", lane="A2", now=takeover_time,
        )
        stale_heartbeat = await lane_state.heartbeat_lane(
            self.collection, owner="alice", run="run1", lane="A2",
            worker_id="w1", attempt=first["doc"]["attempt"], now=takeover_time,
        )

        self.assertEqual(second["doc"]["attempt"], first["doc"]["attempt"] + 1)
        self.assertIsNone(stale_heartbeat)

    async def test_complete_and_fail_reject_superseded_attempts(self):
        await self._lane(lane="A2", run="run2")
        await self._lane(lane="B1", run="run2")
        t0 = datetime.datetime.now(datetime.timezone.utc)
        old_a = await lane_state.claim_lane(
            self.collection, owner="alice", run="run2", worker_id="w1", lane="A2", now=t0,
        )
        old_b = await lane_state.claim_lane(
            self.collection, owner="alice", run="run2", worker_id="w1", lane="B1", now=t0,
        )
        takeover_time = t0 + datetime.timedelta(seconds=lane_state.LEASE_SECONDS + 1)
        await lane_state.claim_lane(
            self.collection, owner="alice", run="run2", worker_id="w2", lane="A2", now=takeover_time,
        )
        await lane_state.claim_lane(
            self.collection, owner="alice", run="run2", worker_id="w2", lane="B1", now=takeover_time,
        )

        stale_complete = await lane_state.complete_lane(
            self.collection, owner="alice", run="run2", lane="A2", worker_id="w1",
            attempt=old_a["doc"]["attempt"], now=takeover_time,
        )
        stale_fail = await lane_state.fail_lane(
            self.collection, owner="alice", run="run2", lane="B1", worker_id="w1",
            attempt=old_b["doc"]["attempt"], reason="stale failure", now=takeover_time,
        )
        completed = await lane_state.complete_lane(
            self.collection, owner="alice", run="run2", lane="A2", worker_id="w2",
            attempt=old_a["doc"]["attempt"] + 1, now=takeover_time,
        )
        failed = await lane_state.fail_lane(
            self.collection, owner="alice", run="run2", lane="B1", worker_id="w2",
            attempt=old_b["doc"]["attempt"] + 1, reason="tests failed", now=takeover_time,
        )

        self.assertIsNone(stale_complete)
        self.assertIsNone(stale_fail)
        self.assertEqual(completed["status"], "done")
        self.assertIsNone(completed["lease_expires"])
        self.assertEqual(failed["status"], "ready")  # first failure: one retry is owed
        self.assertEqual((failed["retries"], failed["failure_reason"]), (1, "tests failed"))
        self.assertIsNone(failed["lease_expires"])

    async def _claim_and_fail(self, lane, worker, reason="boom"):
        claim = await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id=worker, lane=lane)
        self.assertTrue(claim["claimed"], claim["reason"])
        return await lane_state.fail_lane(
            self.collection, owner="alice", run="run1", lane=lane, worker_id=worker,
            attempt=claim["doc"]["attempt"], reason=reason,
        )

    async def test_a_lane_that_keeps_losing_its_worker_stops_after_max_attempts(self):
        await self._lane(lane="A")
        await self._lane(lane="B", depends_on=["A"])
        t = datetime.datetime.now(datetime.timezone.utc)
        step = datetime.timedelta(seconds=lane_state.LEASE_SECONDS + 1)

        for i in range(lane_state.DEFAULT_MAX_ATTEMPTS):  # three workers each claim it, then die
            taken = await lane_state.claim_lane(
                self.collection, owner="alice", run="run1", worker_id=f"w{i}", lane="A", now=t + i * step,
            )
            self.assertTrue(taken["claimed"], taken["reason"])
            self.assertEqual(taken["doc"]["attempt"], i + 1)

        later = t + lane_state.DEFAULT_MAX_ATTEMPTS * step
        fourth = await lane_state.claim_lane(
            self.collection, owner="alice", run="run1", worker_id="w9", lane="A", now=later,
        )

        stored = await self.collection.find_one({"lane": "A"})
        self.assertFalse(fourth["claimed"])
        self.assertEqual((stored["status"], stored["attempt"], stored["lease_expires"]), ("failed_max_retry", 3, None))
        self.assertEqual(stored["events"][-1]["type"], "failed_max_retry")
        docs = await lane_state.list_lanes(self.collection, owner="alice", run="run1")
        self.assertEqual(lane_state.blocked_by_failed(docs), {"B": ["A"]})

    async def test_a_live_lease_is_never_expired_and_expire_lanes_reports_the_count(self):
        await self._lane(lane="A")
        t = datetime.datetime.now(datetime.timezone.utc)
        await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w1", lane="A", now=t)

        early = await lane_state.expire_lanes(self.collection, owner="alice", run="run1", now=t)

        self.assertEqual(early, 0)
        self.assertEqual((await self.collection.find_one({"lane": "A"}))["status"], "claimed")

    async def test_a_manual_retry_gives_an_expired_out_lane_a_whole_new_attempt_budget(self):
        await lane_state.create_lane(
            self.collection, owner="alice", project="demo", run="run1", lane="A",
            memory_id="m", spec="s", depends_on=[], max_attempts=1,
        )
        t = datetime.datetime.now(datetime.timezone.utc)
        await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w1", lane="A", now=t)
        later = t + datetime.timedelta(seconds=lane_state.LEASE_SECONDS + 1)
        await lane_state.expire_lanes(self.collection, owner="alice", run="run1", now=later)

        reopened = await lane_state.retry_lane(self.collection, owner="alice", run="run1", lane="A", now=later)
        retaken = await lane_state.claim_lane(
            self.collection, owner="alice", run="run1", worker_id="w2", lane="A", now=later,
        )
        much_later = later + datetime.timedelta(seconds=lane_state.LEASE_SECONDS + 1)
        await lane_state.expire_lanes(self.collection, owner="alice", run="run1", now=much_later)

        self.assertEqual((reopened["status"], reopened["attempt"], reopened["attempt_floor"]), ("ready", 1, 1))
        self.assertTrue(retaken["claimed"])
        self.assertEqual(retaken["doc"]["attempt"], 2)  # fencing number keeps going up
        self.assertEqual((await self.collection.find_one({"lane": "A"}))["status"], "failed_max_retry")

    async def test_a_first_failure_is_retried_by_another_worker_then_the_lane_fails(self):
        await self._lane(lane="A")

        first = await self._claim_and_fail("A", "w1")

        self.assertEqual((first["status"], first["retries"], first["worker_id"]), ("ready", 1, None))
        self.assertEqual(first["failed_workers"], ["w1"])
        self.assertEqual(first["events"][-1]["retrying"], True)

        second = await self._claim_and_fail("A", "w2", reason="boom again")

        self.assertEqual((second["status"], second["retries"], second["worker_id"]), ("failed", 1, "w2"))
        self.assertEqual(second["failed_workers"], ["w1", "w2"])
        self.assertEqual(second["events"][-1]["retrying"], False)
        self.assertEqual(second["attempt"], 2)  # fencing keeps counting; retries is its own counter

    async def test_dependents_stay_blocked_on_failure_and_release_after_a_manual_retry(self):
        await self._lane(lane="A")
        await self._lane(lane="B", depends_on=["A"])
        await self._lane(lane="C", depends_on=["B"])
        await self._lane(lane="X")
        await self._claim_and_fail("A", "w1")
        await self._claim_and_fail("A", "w2")

        docs = await lane_state.list_lanes(self.collection, owner="alice", run="run1")
        late = await self._lane(lane="D", depends_on=["A"])

        self.assertEqual(lane_state.blocked_by_failed(docs), {"B": ["A"], "C": ["A"]})
        for name in ("B", "C"):
            self.assertEqual((await self.collection.find_one({"lane": name}))["status"], "blocked_depends")
        self.assertEqual((await self.collection.find_one({"lane": "B"}))["pending_deps"], ["A"])
        self.assertEqual((await self.collection.find_one({"lane": "X"}))["status"], "ready")
        self.assertEqual((late["doc"]["status"], late["doc"]["pending_deps"]), ("blocked_depends", ["A"]))

        retried = await lane_state.retry_lane(self.collection, owner="alice", run="run1", lane="A")
        again = await lane_state.retry_lane(self.collection, owner="alice", run="run1", lane="A")
        claim = await lane_state.claim_lane(self.collection, owner="alice", run="run1", worker_id="w3", lane="A")
        await lane_state.complete_lane(
            self.collection, owner="alice", run="run1", lane="A", worker_id="w3", attempt=claim["doc"]["attempt"],
        )
        await lane_state.release_dependents(self.collection, owner="alice", run="run1", lane="A")

        self.assertEqual((retried["status"], retried["retries"]), ("ready", 0))
        self.assertIsNone(again)  # no longer failed
        self.assertEqual((await self.collection.find_one({"lane": "B"}))["status"], "ready")
        self.assertEqual((await self.collection.find_one({"lane": "D"}))["status"], "ready")
        self.assertEqual((await self.collection.find_one({"lane": "C"}))["status"], "blocked_depends")

    async def test_max_retries_zero_fails_the_lane_on_the_first_failure(self):
        await lane_state.create_lane(
            self.collection, owner="alice", project="demo", run="run1", lane="Z",
            memory_id="m", spec="s", depends_on=[], max_retries=0,
        )

        failed = await self._claim_and_fail("Z", "w1")

        self.assertEqual((failed["status"], failed["retries"]), ("failed", 0))


if __name__ == "__main__":
    unittest.main()
