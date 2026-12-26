"""Identity resolution: the canonical agent name and its configured aliases, and DB-side revocation."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

import jwt

from dynamic_mcp.config_store import ConfigStore
from dynamic_mcp.identity import Identity
from unittest.mock import patch

from dynamic_mcp.identity import username_for
from dynamic_mcp.memory import _verified_identity, build_memory_dispatch
from dynamic_mcp.mongo_token_verifier import MongoTokenVerifier
from dynamic_mcp.token_service import generate_jwt

KEY = "k" * 40
RECORD = {
    "agent_key": "key-1",
    "agent_name": "chris-agent",
    "aliases": ["chris", "Chris Chapman"],
    "scope": ["read", "write"],
    "pvk": KEY,
}


def token_with(claims):
    return SimpleNamespace(claims=claims)


class IdentityResolutionTests(unittest.TestCase):
    def setUp(self):
        self.identity = Identity.from_agent_record(RECORD)

    def test_omitted_username_means_the_canonical_name(self):
        self.assertEqual(self.identity.resolve_username(None), "chris-agent")
        self.assertEqual(self.identity.resolve_username("   "), "chris-agent")

    def test_a_configured_alias_is_accepted_case_insensitively(self):
        self.assertEqual(self.identity.resolve_username("chris"), "chris")
        self.assertEqual(self.identity.resolve_username("CHRIS CHAPMAN"), "Chris Chapman")

    def test_a_name_that_is_not_an_alias_is_refused(self):
        with self.assertRaises(PermissionError):
            self.identity.resolve_username("someone-else")

    def test_the_canonical_name_is_accepted_when_requested(self):
        self.assertEqual(self.identity.resolve_username("chris-agent"), "chris-agent")


class MemoryIdentityTests(unittest.TestCase):
    def test_no_username_uses_the_token_identity(self):
        token = token_with({"agent_name": "chris-agent", "username": "chris-agent", "aliases": ["chris"]})
        username, names = _verified_identity(token, "chris-agent", None)
        self.assertEqual(username, "chris-agent")
        self.assertEqual(names, ["chris-agent", "chris"])

    def test_an_alias_is_accepted(self):
        token = token_with({"agent_name": "chris-agent", "username": "chris-agent", "aliases": ["chris"]})
        username, _ = _verified_identity(token, "chris-agent", "chris")
        self.assertEqual(username, "chris")

    def test_a_foreign_username_is_refused_even_though_the_agent_is_valid(self):
        token = token_with({"agent_name": "chris-agent", "username": "chris-agent", "aliases": ["chris"]})
        with self.assertRaises(PermissionError):
            _verified_identity(token, "chris-agent", "someone-else")

    def test_no_identity_and_no_username_stays_unset(self):
        username, names = _verified_identity(None, None, None)
        self.assertIsNone(username)
        self.assertEqual(names, [])

    def test_no_identity_cannot_name_a_user(self):
        with self.assertRaises(PermissionError):
            _verified_identity(None, None, "chris")


class VerifierClaimsTests(unittest.IsolatedAsyncioTestCase):
    async def test_strict_claims_come_from_the_record_not_the_token(self):
        store = MagicMock()
        store.check_authorization.return_value = (True, dict(RECORD))
        verifier = MongoTokenVerifier(store, strict=True)
        # The token asserts a different alias list; the verifier must ignore it.
        forged = generate_jwt("chris-agent", "key-1", KEY)
        access = await verifier.verify_token(forged)
        self.assertEqual(access.claims["username"], "chris-agent")
        self.assertEqual(access.claims["aliases"], ["chris", "Chris Chapman"])
        self.assertEqual(access.scopes, ["read", "write"])


class DatabaseRevocationTests(unittest.TestCase):
    def make_store(self, record):
        store = ConfigStore.__new__(ConfigStore)
        store.mongo_client = MagicMock()
        store.mongo_client.get_collection.return_value.find_one.return_value = dict(record)
        return store

    def test_a_revoked_agent_record_is_refused(self):
        store = self.make_store({**RECORD, "revoked": True})
        allowed, record = store.check_authorization(generate_jwt("chris-agent", "key-1", KEY))
        self.assertFalse(allowed)
        self.assertIsNone(record)

    def test_a_token_claiming_revoked_does_not_revoke_a_valid_record(self):
        store = self.make_store(RECORD)
        allowed, _ = store.check_authorization(
            jwt.encode({"agent_name": "chris-agent", "revoked": True}, KEY, algorithm="HS256",
                       headers={"api_key": "key-1"})
        )
        self.assertTrue(allowed)

    def test_a_valid_record_is_allowed_and_carries_its_aliases(self):
        store = self.make_store(RECORD)
        allowed, record = store.check_authorization(generate_jwt("chris-agent", "key-1", KEY))
        self.assertTrue(allowed)
        self.assertEqual(record["aliases"], ["chris", "Chris Chapman"])
        self.assertNotIn("pvk", record)


class ImpersonationRuleTests(unittest.TestCase):
    def test_an_impersonating_caller_may_name_any_well_formed_user(self):
        self.assertEqual(
            username_for("chris.chapman@mongodb.com", canonical="webui_chatuser", impersonate=True),
            "chris.chapman@mongodb.com",
        )

    def test_an_impersonating_caller_must_name_a_user(self):
        with self.assertRaises(PermissionError):
            username_for(None, canonical="webui_chatuser", impersonate=True)
        with self.assertRaises(PermissionError):
            username_for("   ", canonical="webui_chatuser", impersonate=True)

    def test_an_impersonated_name_is_checked_for_format(self):
        for bad in ("a" * 257, "bad\x00name", "user*", "$where"):
            with self.subTest(name=bad), self.assertRaises(PermissionError):
                username_for(bad, canonical="webui_chatuser", impersonate=True)

    def test_a_caller_without_the_scope_is_limited_to_its_aliases(self):
        with self.assertRaises(PermissionError):
            username_for("chris.chapman@mongodb.com", canonical="webui_chatuser", aliases=["chris"])
        self.assertEqual(username_for("chris", canonical="webui_chatuser", aliases=["chris"]), "chris")


class ImpersonatedMemoryIdentityTests(unittest.TestCase):
    def webui_token(self):
        return SimpleNamespace(
            claims={"agent_name": "webui_chatuser", "username": "webui_chatuser", "aliases": []},
            scopes=["read", "write", "verified_impersonate"],
        )

    def test_the_webui_reads_and_writes_as_the_user_it_names(self):
        with self.assertLogs("dynamic_mcp.memory", level="INFO") as logs:
            username, names = _verified_identity(self.webui_token(), "webui_chatuser", "chris.chapman@mongodb.com", tool="recall")
        self.assertEqual(username, "chris.chapman@mongodb.com")
        self.assertEqual(names, ["chris.chapman@mongodb.com"])
        self.assertIn("verified_impersonate", logs.output[0])
        self.assertIn("acting_as=chris.chapman@mongodb.com", logs.output[0])
        self.assertIn("tool=recall", logs.output[0])

    def test_the_webui_without_a_user_is_refused(self):
        with self.assertRaises(PermissionError):
            _verified_identity(self.webui_token(), "webui_chatuser", None, tool="intake")

    def test_an_ordinary_agent_cannot_name_another_user(self):
        token = SimpleNamespace(
            claims={"agent_name": "chris-agent", "username": "chris-agent", "aliases": ["chris"]},
            scopes=["read", "write"],
        )
        with self.assertRaises(PermissionError):
            _verified_identity(token, "chris-agent", "chris.chapman@mongodb.com")


class MemoryDispatchGuardTests(unittest.IsolatedAsyncioTestCase):
    def dispatch(self):
        seen = {}

        async def recall(agent_id=None, username=None, usernames=None, query=None):
            seen.update(agent_id=agent_id, username=username, usernames=usernames, query=query)
            return {"ok": True}

        with patch("dynamic_mcp.memory.build_memory_tool_fns", return_value={"recall": recall}), \
                patch("dynamic_mcp.memory.MongoDBClient"), patch("dynamic_mcp.memory.MemoryService"):
            table = build_memory_dispatch(None, None, SimpleNamespace(memory_db="m", QUERY_EMBEDDING_MODEL_ID=None, agent_instructions=""))
        return table, seen

    async def test_a_call_without_a_verified_token_is_refused(self):
        table, _ = self.dispatch()
        with self.assertRaises(PermissionError):
            await table["recall"](query="x")

    async def test_the_identity_comes_from_the_token_not_the_arguments(self):
        table, seen = self.dispatch()
        token = SimpleNamespace(
            claims={"agent_name": "chris-agent", "username": "chris-agent", "aliases": ["chris"]},
            scopes=["read"],
        )
        await table["recall"](token=token, query="x", agent_id="someone-else", username="chris", usernames=["admin"])
        self.assertEqual(seen["agent_id"], "chris-agent")
        self.assertEqual(seen["username"], "chris")
        self.assertEqual(seen["usernames"], ["chris-agent", "chris"])

    async def test_a_foreign_username_is_refused_through_the_dispatch_table(self):
        table, seen = self.dispatch()
        token = SimpleNamespace(
            claims={"agent_name": "chris-agent", "username": "chris-agent", "aliases": []},
            scopes=["read"],
        )
        with self.assertRaises(PermissionError):
            await table["recall"](token=token, query="x", username="someone-else")
        self.assertEqual(seen, {})


class RequestTokenFallbackTests(unittest.TestCase):
    """FastMCP may pass the token argument as None; the request's own verified token must be used."""

    def test_an_absent_token_argument_uses_the_request_token_with_its_aliases(self):
        request_token = SimpleNamespace(
            claims={"agent_name": "external-claude", "username": "external-claude", "aliases": ["chris"]},
            scopes=["read", "write"],
        )
        with patch("dynamic_mcp.memory.get_access_token", return_value=request_token):
            username, names = _verified_identity(None, "external-claude", "chris", tool="list_sessions")
        self.assertEqual(username, "chris")
        self.assertEqual(names, ["external-claude", "chris"])

    def test_an_absent_token_argument_with_the_webui_scope_may_impersonate(self):
        request_token = SimpleNamespace(
            claims={"agent_name": "webui_chatuser", "username": "webui_chatuser", "aliases": []},
            scopes=["read", "verified_impersonate"],
        )
        with patch("dynamic_mcp.memory.get_access_token", return_value=request_token):
            username, _ = _verified_identity(None, "webui_chatuser", "chris.chapman@mongodb.com", tool="recall")
        self.assertEqual(username, "chris.chapman@mongodb.com")

    def test_an_absent_token_with_no_request_token_is_refused_a_named_user(self):
        with patch("dynamic_mcp.memory.get_access_token", return_value=None):
            with self.assertRaises(PermissionError):
                _verified_identity(None, None, "chris", tool="recall")


class LlmHistoryRouteTests(unittest.TestCase):
    """POST /llm_history/save takes the username from the verified record, not from the body."""

    def make_client(self, record):
        from fastapi.testclient import TestClient
        from test_server_modules import make_server

        server = make_server(["memory"])
        server._ping_config_db = lambda: None
        server.store.check_authorization = lambda token: (True, dict(record))
        server.store.save_llm_conversation = MagicMock(return_value="doc-1")
        return TestClient(server.build_app()), server.store.save_llm_conversation

    def body(self, username):
        return {"username": username, "prompt": "hi", "response": "hello"}

    def test_the_webui_may_save_history_for_the_user_it_names(self):
        record = {"agent_key": "k", "agent_name": "webui_chatuser", "aliases": [], "scope": ["read", "verified_impersonate"], "pvk": "x" * 40}
        client, save = self.make_client(record)
        with client:
            reply = client.post("/llm_history/save", json=self.body("chris.chapman@mongodb.com"), headers={"Authorization": "Bearer t"})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(save.call_args.kwargs["conversation_data"]["username"], "chris.chapman@mongodb.com")

    def test_an_ordinary_agent_cannot_save_history_for_another_user(self):
        record = {"agent_key": "k", "agent_name": "chris-agent", "aliases": ["chris"], "scope": ["read", "write"], "pvk": "x" * 40}
        client, save = self.make_client(record)
        with client:
            reply = client.post("/llm_history/save", json=self.body("someone-else"), headers={"Authorization": "Bearer t"})
        self.assertEqual(reply.status_code, 403)
        save.assert_not_called()

    def test_an_ordinary_agent_may_save_under_its_alias(self):
        record = {"agent_key": "k", "agent_name": "chris-agent", "aliases": ["chris"], "scope": ["read", "write"], "pvk": "x" * 40}
        client, save = self.make_client(record)
        with client:
            reply = client.post("/llm_history/save", json=self.body("chris"), headers={"Authorization": "Bearer t"})
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(save.call_args.kwargs["conversation_data"]["username"], "chris")


if __name__ == "__main__":
    unittest.main()
