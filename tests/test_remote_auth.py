"""The token check of a host with no database: the remote identity store and its cache."""

import hashlib
import unittest
from types import SimpleNamespace

from dynamic_mcp.remote_auth import MAX_CACHED, RemoteIdentityStore

URL = "http://internal/auth/verify"
IDENTITY = {"agent_key": "key-1", "agent_name": "tester", "scope": ["read", "llm:invoke"], "aliases": []}
TOKEN = "eyJhbGciOi.secret-claims.secret-signature"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeVerifyEndpoint:
    """Stands in for httpx.post: replies from a script and records every request."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def __call__(self, url, headers=None, timeout=None):
        self.requests.append((url, headers, timeout))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply


def answer(status, body=None):
    return SimpleNamespace(status_code=status, json=lambda: body)


class RemoteIdentityStoreTests(unittest.TestCase):
    def make(self, *replies, cache_seconds=60):
        self.clock = Clock()
        self.endpoint = FakeVerifyEndpoint(*replies)
        return RemoteIdentityStore(URL, cache_seconds, post=self.endpoint, clock=self.clock)

    def test_a_200_is_a_valid_token_with_the_returned_identity(self):
        store = self.make(answer(200, IDENTITY))
        self.assertEqual(store.check_authorization(TOKEN), (True, IDENTITY))
        url, headers, timeout = self.endpoint.requests[0]
        self.assertEqual((url, headers, timeout), (URL, {"Authorization": f"Bearer {TOKEN}"}, 5))

    def test_a_401_is_an_invalid_token_and_logs_nothing(self):
        store = self.make(answer(401))
        with self.assertNoLogs("dynamic_mcp.remote_auth", "WARNING"):
            self.assertEqual(store.check_authorization(TOKEN), (False, None))

    def test_any_other_outcome_is_invalid_with_one_warning_that_omits_the_token(self):
        for label, outcome in (
            ("a server error", answer(503)),
            ("a timeout", TimeoutError("took too long")),
            ("a connection error", ConnectionError("refused")),
            ("a reply with no identity", answer(200, {"agent_key": "k"})),
        ):
            with self.subTest(label):
                store = self.make(outcome)
                with self.assertLogs("dynamic_mcp.remote_auth", "WARNING") as logs:
                    self.assertEqual(store.check_authorization(TOKEN), (False, None))
                self.assertEqual(len(logs.records), 1)
                self.assertNotIn(TOKEN, logs.output[0])
                self.assertNotIn("secret-claims", logs.output[0])

    def test_a_second_check_within_the_period_makes_no_request(self):
        store = self.make(answer(200, IDENTITY))
        store.check_authorization(TOKEN)
        self.clock.now += 59
        self.assertEqual(store.check_authorization(TOKEN), (True, IDENTITY))
        self.assertEqual(len(self.endpoint.requests), 1)

    def test_an_expired_entry_is_asked_again(self):
        store = self.make(answer(200, IDENTITY))
        store.check_authorization(TOKEN)
        self.clock.now += 61
        store.check_authorization(TOKEN)
        self.assertEqual(len(self.endpoint.requests), 2)

    def test_the_period_is_configurable_and_zero_keeps_nothing(self):
        store = self.make(answer(200, IDENTITY), cache_seconds=0)
        store.check_authorization(TOKEN)
        store.check_authorization(TOKEN)
        self.assertEqual(len(self.endpoint.requests), 2)

    def test_failures_are_not_cached(self):
        store = self.make(answer(401), answer(200, IDENTITY))
        self.assertEqual(store.check_authorization(TOKEN), (False, None))
        self.assertEqual(store.check_authorization(TOKEN), (True, IDENTITY))
        self.assertEqual(len(self.endpoint.requests), 2)

    def test_entries_are_keyed_by_the_hash_of_the_token(self):
        store = self.make(answer(200, IDENTITY))
        store.check_authorization(TOKEN)
        self.assertEqual(list(store._cache), [hashlib.sha256(TOKEN.encode()).hexdigest()])

    def test_the_cache_holds_at_most_1024_entries(self):
        store = self.make(answer(200, IDENTITY))
        for number in range(MAX_CACHED + 10):
            store.check_authorization(f"token-{number}")
        self.assertEqual(len(store._cache), MAX_CACHED)
        # The oldest entries made room, so the newest token is still answered from the cache.
        requests = len(self.endpoint.requests)
        store.check_authorization(f"token-{MAX_CACHED + 9}")
        self.assertEqual(len(self.endpoint.requests), requests)

    def test_a_caller_changing_the_returned_record_does_not_change_the_cache(self):
        store = self.make(answer(200, IDENTITY))
        _, record = store.check_authorization(TOKEN)
        record["token"] = TOKEN
        record["scope"].append("write")
        _, again = store.check_authorization(TOKEN)
        self.assertEqual(again, IDENTITY)


if __name__ == "__main__":
    unittest.main()
