"""Set up the MongoDB collections, seeds and indexes used by dynamic-mcp."""

import argparse
import asyncio
import base64
import importlib.resources
import json
import os
import re
import sys
import uuid
from typing import Any, Dict, Iterable, Optional

from bson import json_util
from pymongo import ASCENDING, DESCENDING, UpdateOne
from pymongo.operations import SearchIndexModel

from dynamic_mcp.embeddings import EmbeddingClient
from dynamic_mcp.mongodb_client import MongoDBClient
from dynamic_mcp.settings import load_settings
from dynamic_mcp.token_service import generate_jwt, parse_scope


SEED_DIR = importlib.resources.files("dynamic_mcp.setup") / "seeds"

COLLECTIONS = (
    "agent_identities",
    "mcp_cache",
    "mcp_tools",
    "llm_history",
    "memory_episodic",
    "memory_semantic",
)

# The AirbnbSearch seed tools search this index and field.
AIRBNB_DATABASE = "sample_airbnb"
AIRBNB_COLLECTION = "listingsAndReviews"
AIRBNB_VECTOR_INDEX = "listing_vector_index"
AIRBNB_VECTOR_FIELD = "embedding"
AIRBNB_FILTER_FIELDS = (
    "address.country_code", "address.market", "address.suburb", "beds", "bedrooms", "property_type",
)
AIRBNB_TEXT_FIELDS = ("name", "summary", "description", "property_type", "room_type", "bed_type", "address")


def mongo_url(settings: Any) -> str:
    value = getattr(settings, "mongo_url", None)
    if callable(value):
        return value()
    if isinstance(value, str):
        return value
    raise RuntimeError("The settings object must provide mongo_url()")


def ensure_collections(client: MongoDBClient, settings: Any) -> Dict[str, int]:
    if not client.sync_connect_to_mongodb():
        raise RuntimeError("Could not connect to MongoDB")

    database_name = getattr(settings, "mcp_config_db", "mcp_config")
    database = client.db
    if database is None:
        database = client.client[database_name]
        client.db = database

    existing = set(database.list_collection_names())
    created = 0
    for name in COLLECTIONS:
        if name not in existing:
            database.create_collection(name)
            created += 1
    return {"created": created, "present": len(COLLECTIONS)}


def load_seed(name: str) -> list:
    path = SEED_DIR / name
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle, object_hook=json_util.object_hook)
    if not isinstance(data, list):
        raise RuntimeError(f"Seed {name} must contain a JSON array")
    return data


def seed_tools(client: MongoDBClient, settings: Any, replace: bool) -> Dict[str, int]:
    database_name = getattr(settings, "mcp_config_db", "mcp_config")
    collection = client.client[database_name]["mcp_tools"]
    records = load_seed("mcp_config.mcp_tools.json")
    inserted = 0
    updated = 0
    url = mongo_url(settings)

    for record in records:
        name = record.get("Name")
        if not name:
            raise RuntimeError("Every mcp_tools seed record must include Name")
        module_info = record.get("module_info") or {}
        module_info["url"] = url
        record["module_info"] = module_info

        if replace:
            result = collection.replace_one({"Name": name}, record, upsert=True)
        else:
            result = collection.update_one({"Name": name}, {"$setOnInsert": record}, upsert=True)
        if result.upserted_id is not None:
            inserted += 1
        elif replace and result.modified_count:
            updated += 1

    return {"inserted": inserted, "updated": updated, "total": len(records)}


def embed_seed_records(records: list, llm_client) -> None:
    async def embed_all() -> list:
        return [await llm_client.generate_embedding(record["content"], is_query=False) for record in records]

    for record, result in zip(records, asyncio.run(embed_all())):
        record["embedding"] = result["vector"]


def seed_memory(client: MongoDBClient, settings: Any, replace: bool) -> Dict[str, int]:
    database_name = getattr(settings, "memory_db", "mcp_config")
    collection = client.client[database_name]["memory_semantic"]
    records = load_seed("mcp_config.memory_semantic.json")
    inserted = 0
    updated = 0

    # Some seed records carry no vector; embed those only when they are about to be written.
    unembedded = [
        record for record in records
        if not record.get("embedding")
        and (replace or collection.count_documents({"_id": record["_id"]}, limit=1) == 0)
    ]
    if unembedded:
        embed_seed_records(unembedded, EmbeddingClient(settings))

    for record in records:
        if replace:
            result = collection.replace_one({"_id": record["_id"]}, record, upsert=True)
        else:
            result = collection.update_one({"_id": record["_id"]}, {"$setOnInsert": record}, upsert=True)
        if result.upserted_id is not None:
            inserted += 1
        elif replace and result.modified_count:
            updated += 1

    return {"inserted": inserted, "updated": updated, "embedded": len(unembedded), "total": len(records)}


def ensure_regular_indexes(client: MongoDBClient, settings: Any) -> Dict[str, int]:
    database_name = getattr(settings, "memory_db", "mcp_config")

    episodic = client.client[database_name]["memory_episodic"]
    episodic.create_index([("scope", ASCENDING), ("username", ASCENDING), ("session_id", ASCENDING)], name="memory_scope_session_idx")
    episodic.create_index([("session_id", ASCENDING), ("created_at", ASCENDING)], name="memory_session_created_idx")

    semantic = client.client[database_name]["memory_semantic"]
    strategy_keys = [("strategy_key", ASCENDING), ("version_seq", DESCENDING)]
    existing = [name for name, info in semantic.index_information().items() if list(info["key"]) == strategy_keys]
    if existing:
        # An index on the same keys cannot be created twice; its options are left as they are.
        print(f"regular_indexes kept the existing strategy index '{existing[0]}'")
    else:
        semantic.create_index(strategy_keys, unique=True, sparse=True, name="memory_strategy_version_unique")
    semantic.create_index([("memory_type", ASCENDING), ("created_at", ASCENDING)], name="memory_type_created_idx")

    cache = client.client[database_name]["mcp_cache"]
    cache.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0, name="mcp_cache_entry_ttl")

    return {"regular_index_sets": 3}


def ensure_vector_indexes(client: MongoDBClient, settings: Any) -> Dict[str, int]:
    database_name = getattr(settings, "memory_db", "mcp_config")

    episodic = client.client[database_name]["memory_episodic"]
    semantic = client.client[database_name]["memory_semantic"]

    def existing(collection) -> set:
        return {item.get("name") for item in collection.list_search_indexes()}

    created = 0

    if "memory_episodic_vector_index" not in existing(episodic):
        episodic.create_search_index(model=SearchIndexModel(
            name="memory_episodic_vector_index",
            type="vectorSearch",
            definition={"fields": [
                {"type": "vector", "path": "embedding", "numDimensions": 1024, "similarity": "cosine"},
                {"type": "filter", "path": "scope"},
                {"type": "filter", "path": "agent_id"},
                {"type": "filter", "path": "username"},
                {"type": "filter", "path": "session_id"},
                {"type": "filter", "path": "memory_type"},
                {"type": "filter", "path": "tags"},
                {"type": "filter", "path": "entities"},
                {"type": "filter", "path": "importance"},
            ]},
        ))
        created += 1

    if "memory_semantic_vector_index" not in existing(semantic):
        semantic.create_search_index(model=SearchIndexModel(
            name="memory_semantic_vector_index",
            type="vectorSearch",
            definition={"fields": [
                {"type": "vector", "path": "embedding", "numDimensions": 1024, "similarity": "cosine"},
                {"type": "filter", "path": "scope"},
                {"type": "filter", "path": "agent_id"},
                {"type": "filter", "path": "username"},
                {"type": "filter", "path": "session_id"},
                {"type": "filter", "path": "memory_type"},
                {"type": "filter", "path": "strategy_key"},
                {"type": "filter", "path": "tags"},
                {"type": "filter", "path": "entities"},
                {"type": "filter", "path": "importance"},
            ]},
        ))
        created += 1

    if "memory_semantic_fulltext_index" not in existing(semantic):
        semantic.create_search_index(model=SearchIndexModel(
            name="memory_semantic_fulltext_index",
            type="search",
            definition={"mappings": {"dynamic": False, "fields": {
                "content": {"type": "string"},
                "tags": {"type": "string"},
                "memory_type": {"type": "string"},
            }}},
        ))
        created += 1

    return {"created": created}


def airbnb_collection(client: MongoDBClient):
    database = client.client[AIRBNB_DATABASE]
    if AIRBNB_COLLECTION not in database.list_collection_names():
        raise RuntimeError(
            f"{AIRBNB_DATABASE}.{AIRBNB_COLLECTION} was not found. "
            "Load the Atlas sample dataset into this cluster first."
        )
    return database[AIRBNB_COLLECTION]


def ensure_airbnb_vector_index(collection) -> Dict[str, int]:
    if AIRBNB_VECTOR_INDEX in {item.get("name") for item in collection.list_search_indexes()}:
        return {"created": 0}
    fields = [{"type": "vector", "path": AIRBNB_VECTOR_FIELD, "numDimensions": 1024, "similarity": "cosine"}]
    fields += [{"type": "filter", "path": path} for path in AIRBNB_FILTER_FIELDS]
    collection.create_search_index(model=SearchIndexModel(
        name=AIRBNB_VECTOR_INDEX, type="vectorSearch", definition={"fields": fields},
    ))
    return {"created": 1}


def airbnb_text(document: dict) -> str:
    """The text embedded for one listing: its descriptive fields, without JSON punctuation."""
    selected = {field: document[field] for field in AIRBNB_TEXT_FIELDS if document.get(field)}
    return re.sub(r'[{}\[\]",]', "", json_util.dumps(selected))


async def embed_airbnb_listings(collection, embedder, limit: int = 0, batch_size: int = 100) -> Dict[str, int]:
    """Embed listings that have no vector yet, so a stopped run can be continued."""
    cursor = collection.find(
        {AIRBNB_VECTOR_FIELD: {"$exists": False}}, {field: 1 for field in AIRBNB_TEXT_FIELDS},
    )
    if limit:
        cursor = cursor.limit(limit)

    async def embed(batch: list) -> int:
        vectors = await embedder.embed_documents([airbnb_text(document) for document in batch])
        collection.bulk_write([
            UpdateOne({"_id": document["_id"]}, {"$set": {AIRBNB_VECTOR_FIELD: result["vector"]}})
            for document, result in zip(batch, vectors)
        ])
        return len(batch)

    embedded = 0
    batch: list = []
    for document in cursor:
        batch.append(document)
        if len(batch) == batch_size:
            embedded += await embed(batch)
            batch = []
            print(f"airbnb_vectors embedded {embedded}", flush=True)
    if batch:
        embedded += await embed(batch)
    return {"embedded": embedded}


def prepare_airbnb(client: MongoDBClient, settings: Any, limit: int) -> Dict[str, int]:
    collection = airbnb_collection(client)
    index = ensure_airbnb_vector_index(collection)
    vectors = asyncio.run(embed_airbnb_listings(collection, EmbeddingClient(settings), limit))
    return {"index_created": index["created"], **vectors}


def ensure_agent_identity(
    client: MongoDBClient,
    agent_name: str,
    agent_key: Optional[str],
    pvk: Optional[str],
    scope: str,
) -> Dict[str, Any]:
    collection = client.db["agent_identities"]
    scopes = parse_scope(scope)
    existing = collection.find_one({"agent_name": agent_name})

    if existing:
        existing.pop("_id", None)
        metadata = existing
        resolved_agent_key = metadata.get("agent_key") or agent_key or str(uuid.uuid4())
        resolved_pvk = metadata.get("pvk") or pvk or base64.b64encode(os.urandom(32)).decode("ascii")
        metadata.setdefault("scope", scopes)
        metadata["agent_key"] = resolved_agent_key
        metadata["pvk"] = resolved_pvk
        collection.replace_one({"agent_name": agent_name}, metadata, upsert=True)
        created = False
    else:
        metadata = {
            "agent_name": agent_name,
            "agent_key": agent_key or str(uuid.uuid4()),
            "pvk": pvk or base64.b64encode(os.urandom(32)).decode("ascii"),
            "scope": scopes,
        }
        collection.insert_one(metadata)
        created = True

    token = generate_jwt(metadata["agent_name"], metadata["agent_key"], metadata["pvk"])
    return {"created": created, "agent_name": agent_name, "agent_key": metadata["agent_key"], "scope": scopes, "token": token}


def write_token(path: str, token: str) -> None:
    """Write the agent token to a file readable only by its owner."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    os.chmod(path, 0o600)


def main(argv: Optional[list] = None) -> None:
    parser = argparse.ArgumentParser(description="Set up dynamic-mcp MongoDB state")
    parser.add_argument("--load-tools", action="store_true", help="Load mcp_tools seed records")
    parser.add_argument("--replace-tools", action="store_true", help="Replace existing mcp_tools records from the seed")
    parser.add_argument("--load-memory", action="store_true", help="Load memory_semantic seed records")
    parser.add_argument("--replace-memory", action="store_true", help="Replace existing memory seed records")
    parser.add_argument("--seed-agent", action="store_true", help="Create or read a development agent identity")
    parser.add_argument("--agent-name", default="webui_chatuser")
    parser.add_argument("--agent-key")
    parser.add_argument("--pvk")
    parser.add_argument("--scope", default="read,write,llm:invoke")
    parser.add_argument("--token-file", help="With --seed-agent: write the agent token to this file instead of printing it")
    parser.add_argument(
        "--airbnb-vectors", action="store_true",
        help="Create the Airbnb vector index and embed the listings that have no vector",
    )
    parser.add_argument("--airbnb-limit", type=int, default=0, help="Embed at most this many listings (default: all)")
    parser.add_argument("--dry-run", action="store_true", help="Print the planned phases and exit")
    args = parser.parse_args(argv)

    phases = ["collections", "regular_indexes", "vector_indexes"]
    if args.load_tools:
        phases.append("mcp_tools_seed")
    if args.load_memory:
        phases.append("memory_seed")
    if args.airbnb_vectors:
        phases.append("airbnb_vectors")
    if args.seed_agent:
        phases.append("agent_identity")

    print(json.dumps({"phases": phases, "dry_run": args.dry_run}, indent=2))
    if args.dry_run:
        return

    settings = load_settings()
    client = MongoDBClient(settings=settings)

    print("collections", json.dumps(ensure_collections(client, settings)))
    print("regular_indexes", json.dumps(ensure_regular_indexes(client, settings)))
    print("vector_indexes", json.dumps(ensure_vector_indexes(client, settings)))

    if args.load_tools:
        print("mcp_tools_seed", json.dumps(seed_tools(client, settings, args.replace_tools)))
    if args.load_memory:
        print("memory_seed", json.dumps(seed_memory(client, settings, args.replace_memory)))
    if args.airbnb_vectors:
        print("airbnb_vectors", json.dumps(prepare_airbnb(client, settings, args.airbnb_limit)))
    if args.seed_agent:
        result = ensure_agent_identity(client, args.agent_name, args.agent_key, args.pvk, args.scope)
        print("agent_identity", json.dumps({k: v for k, v in result.items() if k != "token"}))
        if args.token_file:
            write_token(args.token_file, result["token"])
            print(f"agent token written to {args.token_file}")
        else:
            print("JWT:")
            print(result["token"])

    if hasattr(client, "close"):
        client.close()
    elif hasattr(client.client, "close"):
        client.client.close()
    print("setup complete")
