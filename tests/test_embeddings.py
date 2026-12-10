"""Embedding, cache and rerank behaviour of the model client, with Voyage and the cache faked."""

import io
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx

from dynamic_mcp.bedrock_client import ServerBedrockClient
from dynamic_mcp.embeddings import EmbeddingClient

HTTP_CLIENT = "dynamic_mcp.embeddings.httpx.AsyncClient"
EMBED_URL = "https://ai.mongodb.com/v1/embeddings"
RERANK_URL = "https://ai.mongodb.com/v1/rerank"
SETTINGS = {
    "TOOL_NAME": "demo", "IS_LOCAL": True, "aws_region": "us-east-1",
    "LLM_MODEL_ID": "model", "LLM_MAX_ITERATIONS": 1, "mcp_config_db": "cfg",
    "mcp_config_col": "tools", "memory_db": "cfg", "agent_instructions": "be brief",
    "EMBEDDING_MODEL_ID": "voyage-4", "QUERY_EMBEDDING_MODEL_ID": "voyage-4-lite",
    "mongo_voyage_apikey": lambda: "k",
}
RANKED = [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.2}]


def embedder(client):
    """The object that holds the lazily created Voyage and cache handles."""
    return client.embeddings


def vector(index=0):
    return [0.5, 0.25 * (index + 1)]


class FakeCacheCollection:
    def __init__(self):
        self.docs = {}

    async def index_information(self):
        return {}

    async def create_index(self, *args, **kwargs):
        return "cache_ttl"

    async def find_one(self, query):
        return self.docs.get(query["_id"])

    async def update_one(self, query, update, upsert=False):
        self.docs.setdefault(query["_id"], {"_id": query["_id"]}).update(update["$set"])


class FakeCacheMongo:
    def __init__(self):
        self.collection = FakeCacheCollection()

    async def ensure_connection(self):
        return True

    def get_collection(self, name):
        return self.collection


class EmbeddingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        real_client = httpx.AsyncClient

        def respond(request):
            body = json.loads(request.content)
            self.requests.append((str(request.url), body))
            if str(request.url) == RERANK_URL:
                return httpx.Response(200, json={"data": RANKED})
            texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
            data = [{"index": i, "embedding": vector(i)} for i in range(len(texts))]
            return httpx.Response(200, json={"data": list(reversed(data))})

        patcher = patch(
            HTTP_CLIENT,
            lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = ServerBedrockClient(SimpleNamespace(**SETTINGS))
        self.cache = FakeCacheMongo()
        embedder(self.client)._cache_mongo = self.cache

    async def asyncTearDown(self):
        http = getattr(embedder(self.client), "_voyage_http", None)
        if http is not None:
            await http.aclose()

    async def test_query_embed_uses_the_query_model_and_returns_vector_and_model(self):
        result = await self.client.generate_embedding("find me")

        self.assertEqual(
            self.requests,
            [(EMBED_URL, {"input": "find me", "model": "voyage-4-lite", "input_type": "query"})],
        )
        self.assertEqual(result, {"embedding_model": "voyage-4-lite", "vector": vector()})

    async def test_repeated_query_embed_is_served_from_the_cache(self):
        first = await self.client.generate_embedding("find me")
        second = await self.client.generate_embedding("find me")

        self.assertEqual(len(self.requests), 1)
        self.assertEqual(second, first)

    async def test_document_embed_is_not_cached(self):
        for _ in range(2):
            result = await self.client.generate_embedding("stored text", is_query=False)

        self.assertEqual(
            self.requests,
            [(EMBED_URL, {"input": "stored text", "model": "voyage-4", "input_type": "document"})] * 2,
        )
        self.assertEqual(result, {"embedding_model": "voyage-4", "vector": vector()})
        self.assertEqual(self.cache.collection.docs, {})

    async def test_embed_cache_switched_off_calls_voyage_every_time(self):
        with patch.dict(os.environ, {"EMBED_CACHE": "0"}):
            await self.client.generate_embedding("find me")
            await self.client.generate_embedding("find me")

        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.cache.collection.docs, {})

    async def test_direct_voyage_calls_embed_one_document_and_a_batch_in_input_order(self):
        single = await self.client.generate_voyage_embeddings("a", is_query=False)
        batch = await self.client.generate_voyage_embeddings_batch(["a", "b"])

        self.assertEqual(single, {"embedding_model": "voyage-4", "vector": vector()})
        self.assertEqual(
            batch,
            [{"embedding_model": "voyage-4", "vector": vector(0)}, {"embedding_model": "voyage-4", "vector": vector(1)}],
        )
        self.assertEqual(
            self.requests[1],
            (EMBED_URL, {"input": ["a", "b"], "model": "voyage-4", "input_type": "document"}),
        )

    async def test_non_voyage_model_is_embedded_through_the_bedrock_runtime(self):
        runtime = MagicMock()
        runtime.invoke_model.side_effect = lambda **kwargs: {
            "body": io.BytesIO(json.dumps({"embedding": vector()}).encode()),
        }
        with patch("boto3.client", return_value=runtime) as make_client:
            client = ServerBedrockClient(SimpleNamespace(**SETTINGS))
            result = await client.generate_embedding("stored text", model_id="amazon.titan-embed", is_query=False)

        self.assertEqual(make_client.call_args.args[0], "bedrock-runtime")
        call = runtime.invoke_model.call_args.kwargs
        self.assertEqual(call["modelId"], "amazon.titan-embed")
        self.assertEqual(json.loads(call["body"]), {"inputText": "stored text"})
        self.assertEqual(result, {"embedding_model": "amazon.titan-embed", "vector": vector()})
        self.assertEqual(self.requests, [])

    async def test_document_batches_follow_the_configured_embedding_model(self):
        voyage = await self.client.embed_documents(["a", "b"])
        self.assertEqual(
            self.requests,
            [(EMBED_URL, {"input": ["a", "b"], "model": "voyage-4", "input_type": "document"})],
        )
        self.assertEqual([item["vector"] for item in voyage], [vector(0), vector(1)])

        runtime = MagicMock()
        runtime.invoke_model.side_effect = lambda **kwargs: {
            "body": io.BytesIO(json.dumps({"embedding": vector()}).encode()),
        }
        with patch("boto3.client", return_value=runtime):
            titan = EmbeddingClient(SimpleNamespace(**{**SETTINGS, "EMBEDDING_MODEL_ID": "amazon.titan-embed"}))
            titan._cache_mongo = self.cache
            results = await titan.embed_documents(["a", "b"])
        self.assertEqual([item["embedding_model"] for item in results], ["amazon.titan-embed"] * 2)
        self.assertEqual(runtime.invoke_model.call_count, 2)
        self.assertEqual(len(self.requests), 1)

    async def test_bedrock_embedding_without_aws_extra_has_an_install_hint(self):
        client = EmbeddingClient(SimpleNamespace(aws_region="us-east-1"))
        with patch.dict(sys.modules, {"boto3": None}):
            with self.assertRaisesRegex(
                ImportError,
                r'Bedrock embedding needs dynamic-mcp\[aws\]: pip install "dynamic-mcp\[aws\]"',
            ):
                await client.generate_embedding(
                    "stored text",
                    model_id="amazon.titan-embed",
                    is_query=False,
                )

    async def test_rerank_returns_the_api_data_and_repeats_from_the_cache(self):
        first = await self.client.rerank("q", ["a", "b"])
        second = await self.client.rerank("q", ["a", "b"])

        self.assertEqual(
            self.requests,
            [(RERANK_URL, {
                "query": "q", "documents": ["a", "b"], "model": "rerank-2.5",
                "truncation": True, "top_k": 10,
            })],
        )
        self.assertEqual(first, RANKED)
        # A cache hit adds the document text; the uncached reply is the API's data as sent.
        self.assertEqual(
            second,
            [
                {"index": 1, "relevance_score": 0.9, "document": "b"},
                {"index": 0, "relevance_score": 0.2, "document": "a"},
            ],
        )


if __name__ == "__main__":
    unittest.main()
