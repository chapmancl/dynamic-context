"""Focused checks for session-list ownership filtering without a live database."""

import unittest
from importlib.resources import files
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bson import ObjectId

from dynamic_mcp.memory import build_memory_dispatch, register_memory_tools
from dynamic_mcp.memory.memservice import (
    COLLECTION_EPISODIC,
    COLLECTION_SEMANTIC,
    MemoryService,
)
from dynamic_mcp.memory.scope import build_scope_filter


class PackageDataTests(unittest.TestCase):
    def test_agent_and_memory_assets_are_bundled(self):
        self.assertTrue(files("dynamic_mcp.agent").joinpath("agent_tools.json").is_file())
        self.assertTrue(files("dynamic_mcp.memory").joinpath("memory_indexes.json").is_file())


class MemoryServiceInjectionTests(unittest.TestCase):
    def test_build_memory_dispatch_keeps_default_service_construction(self):
        settings = SimpleNamespace(
            memory_db="memory-db",
            QUERY_EMBEDDING_MODEL_ID="query-model",
            agent_instructions="instructions",
        )
        db_client = object()
        llm_client = object()
        memory_db_client = object()
        service = object()
        async def intake(**kwargs):
            return kwargs

        dispatch = {"intake": intake}

        with (
            patch("dynamic_mcp.memory.MongoDBClient", return_value=memory_db_client) as create_client,
            patch("dynamic_mcp.memory.MemoryService", return_value=service) as create_service,
            patch("dynamic_mcp.memory.build_memory_tool_fns", return_value=dispatch) as build_fns,
        ):
            result = build_memory_dispatch(db_client, llm_client, settings)

        create_client.assert_called_once_with(settings)
        create_service.assert_called_once_with(
            db_client=memory_db_client,
            llm_client=llm_client,
            memory_db_name="memory-db",
            query_embedding_model_id="query-model",
            agent_instructions="instructions",
        )
        build_fns.assert_called_once_with(service)
        self.assertEqual(set(result), {"intake"})

    def test_build_memory_dispatch_uses_supplied_service(self):
        service = object()

        async def intake(**kwargs):
            return kwargs

        with patch("dynamic_mcp.memory.build_memory_tool_fns", return_value={"intake": intake}) as build_fns:
            result = build_memory_dispatch(None, None, None, service=service)

        build_fns.assert_called_once_with(service)
        self.assertEqual(set(result), {"intake"})

    def test_register_memory_tools_uses_supplied_service(self):
        service = object()
        dispatch = {"intake": object()}

        class MCP:
            def tool(self):
                return lambda function: function

        with patch("dynamic_mcp.memory.build_memory_tool_fns", return_value=dispatch) as build_fns:
            result = register_memory_tools(MCP(), None, None, None, service=service)

        build_fns.assert_called_once_with(service)
        self.assertEqual(set(result), {
            "intake", "recall", "reflect", "query", "list_sessions",
            "schema_declare", "strategy_store", "strategy_recall", "get_instructions",
        })


class ListSessionsTests(unittest.IsolatedAsyncioTestCase):
    async def test_similar_existing_hides_other_users_and_sessions(self):
        service = MemoryService(db_client=None, llm_client=None, memory_db_name="test")
        service._col = lambda name: object()
        service._run_vector_search = AsyncMock(return_value=[
            {"_id": ObjectId(), "scope": 20, "username": "other", "content": "private", "vs_score": 0.99},
            {"_id": ObjectId(), "scope": 30, "username": "me", "session_id": "other", "content": "old", "vs_score": 0.99},
            {"_id": ObjectId(), "scope": 30, "username": "me", "session_id": "mine", "content": "mine", "vs_score": 0.8},
            {"_id": ObjectId(), "scope": 0, "content": "shared", "vs_score": 0.8},
        ])

        matches, has_near_duplicates = await service._check_similar_existing(
            new_doc_id=str(ObjectId()), vector=[0.1], agent_id="service", username="me", session_id="mine",
        )

        self.assertEqual({match["content"] for match in matches}, {"mine", "shared"})
        self.assertFalse(has_near_duplicates)

    async def test_scope_filter_accepts_verified_aliases_and_session(self):
        clauses = build_scope_filter(
            agent_id="agent-1", usernames=["verified-user", "legacy-alias"], session_id="mine",
        )
        names = {"$in": ["verified-user", "legacy-alias"]}
        self.assertIn({"scope": 20, "username": names}, clauses)
        self.assertIn({"scope": 30, "username": names, "session_id": "mine"}, clauses)
        self.assertIn({"scope": 40, "username": names, "agent_id": "agent-1", "session_id": "mine"}, clauses)
        self.assertIn({"scope": 20, "username": "verified-user"},
                      build_scope_filter(username="verified-user"))

    async def test_scope_is_intersected_with_caller_filter_before_grouping(self):
        pipelines = []

        class Collection:
            async def aggregate(self, pipeline):
                pipelines.append(pipeline)
                yield {
                    "_id": "mine", "memory_count": 2,
                    "last_updated_at": 123, "last_memory_type": "conversation",
                }

        service = MemoryService(db_client=None, llm_client=None, memory_db_name="test")
        service._ensure_connected = AsyncMock()
        service._col = lambda name: Collection()

        result = await service.list_sessions(
            filter={"$or": [{"username": "another-user"}]},
            limit=5, agent_id="agent-1", usernames=["verified-user", "legacy-alias"],
        )

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["sessions"][0]["session_id"], "mine")
        self.assertEqual(pipelines[0][0], {"$match": {"$and": [
            {"$or": [{"username": "another-user"}]},
            {"session_id": {"$ne": None}},
            {"$or": build_scope_filter(
                agent_id="agent-1", usernames=["verified-user", "legacy-alias"],
            )},
        ]}})
        self.assertEqual(pipelines[0][1]["$group"]["_id"], "$session_id")
        self.assertEqual(pipelines[0][1]["$group"]["last_updated_at"], {
            "$max": {"$ifNull": ["$last_updated_at", {
                "$ifNull": ["$updated_at", "$created_at"],
            }]},
        })

    async def test_intake_persists_last_updated_at_on_insert_and_update(self):
        collection = MagicMock()
        memory_id = ObjectId()
        collection.insert_one = AsyncMock(return_value=MagicMock(inserted_id=memory_id))
        collection.update_one = AsyncMock(return_value=MagicMock(matched_count=1))

        llm_client = MagicMock()
        llm_client.generate_embedding = AsyncMock(return_value={"vector": [0.1]})
        service = MemoryService(db_client=None, llm_client=llm_client, memory_db_name="test")
        service._ensure_connected = AsyncMock()
        service._col = lambda name: collection
        service._check_similar_existing = AsyncMock(return_value=([], False))

        await service.intake(content="new memory", session_id="mine", username="me")
        inserted = collection.insert_one.call_args.args[0]
        self.assertEqual(inserted["last_updated_at"], inserted["created_at"])
        self.assertEqual(inserted["updated_at"], inserted["last_updated_at"])

        await service.intake(_id=str(memory_id), payload={"status": "done"})
        updated = collection.update_one.call_args.args[1]["$set"]
        self.assertEqual(updated["last_updated_at"], updated["updated_at"])
        self.assertGreaterEqual(updated["last_updated_at"], inserted["last_updated_at"])

    async def test_intake_updates_scope_only_when_explicitly_supplied(self):
        collections = {
            COLLECTION_EPISODIC: MagicMock(),
            COLLECTION_SEMANTIC: MagicMock(),
        }
        for collection in collections.values():
            collection.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
        service = MemoryService(db_client=None, llm_client=None, memory_db_name="test")
        service._ensure_connected = AsyncMock()
        service._col = lambda name: collections[name]

        await service.intake(_id=str(ObjectId()), scope=20)
        scoped_update = collections[COLLECTION_SEMANTIC].update_one.call_args.args[1]["$set"]
        self.assertEqual(scoped_update["scope"], 20)

        await service.intake(_id=str(ObjectId()))
        unscoped_update = collections[COLLECTION_EPISODIC].update_one.call_args.args[1]["$set"]
        self.assertNotIn("scope", unscoped_update)

    async def test_intake_rejects_scope_changes_across_collections(self):
        cases = [
            (COLLECTION_EPISODIC, COLLECTION_SEMANTIC, 20),
            (COLLECTION_SEMANTIC, COLLECTION_EPISODIC, 30),
        ]
        for existing_collection, target_collection, target_scope in cases:
            with self.subTest(existing_collection=existing_collection, target_scope=target_scope):
                memory_id = ObjectId()
                collections = {
                    COLLECTION_EPISODIC: MagicMock(),
                    COLLECTION_SEMANTIC: MagicMock(),
                }
                collections[target_collection].update_one = AsyncMock(
                    return_value=MagicMock(matched_count=0)
                )
                collections[existing_collection].find_one = AsyncMock(
                    return_value={"_id": memory_id}
                )
                collections[existing_collection].update_one = AsyncMock(
                    return_value=MagicMock(matched_count=1)
                )
                service = MemoryService(db_client=None, llm_client=None, memory_db_name="test")
                service._ensure_connected = AsyncMock()
                service._col = lambda name: collections[name]

                result = await service.intake(_id=str(memory_id), scope=target_scope)

                self.assertIn("Bad parameter", result["error"])
                collections[target_collection].update_one.assert_awaited_once()
                collections[existing_collection].update_one.assert_not_awaited()

    async def test_intake_rejects_unsupported_scope_on_update(self):
        collection = MagicMock()
        collection.update_one = AsyncMock(return_value=MagicMock(matched_count=1))
        service = MemoryService(db_client=None, llm_client=None, memory_db_name="test")
        service._ensure_connected = AsyncMock()
        service._col = lambda name: collection

        result = await service.intake(_id=str(ObjectId()), scope=25)

        self.assertIn("Bad parameter", result["error"])
        collection.update_one.assert_not_awaited()


class Rows:
    """Stands in for a Motor cursor."""

    def __init__(self, rows):
        self.rows = rows

    async def __aiter__(self):
        for row in self.rows:
            yield row


class ReflectTests(unittest.IsolatedAsyncioTestCase):
    async def test_summarise_stores_the_text_the_model_returns(self):
        llm = SimpleNamespace(invoke_converse_text=AsyncMock(return_value="what happened"))
        service = MemoryService(db_client=None, llm_client=llm, memory_db_name="test")
        collection = MagicMock()
        collection.find.return_value = Rows([{"_id": ObjectId(), "memory_type": "task", "content": "did a thing"}])
        collection.update_many = AsyncMock()
        service._ensure_connected = AsyncMock()
        service._col = lambda name: collection
        service.intake = AsyncMock(return_value={"id": "summary-id"})
        service._link_memories = AsyncMock()

        result = await service.reflect(session_id="s1")

        self.assertEqual(
            (result["summary"], result["summary_id"], result["memories_reflected"]), ("what happened", "summary-id", 1)
        )
        self.assertIn("did a thing", llm.invoke_converse_text.await_args.args[0])
        self.assertEqual(service.intake.await_args.kwargs["content"], "what happened")


if __name__ == "__main__":
    unittest.main()