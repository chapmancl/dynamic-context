"""Validate setup seeds and setup entry-point wiring."""

import asyncio
import contextlib
import importlib.resources
import io
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from pymongo import UpdateOne

from dynamic_mcp import setup
from dynamic_mcp.tools import builtin_registry
from dynamic_mcp.tools.multi_step import validate_function_config


ROOT = Path(__file__).resolve().parents[1]
SEEDS = importlib.resources.files("dynamic_mcp.setup") / "seeds"
SEED_NAMES = ["mcp_config.mcp_tools.json", "mcp_config.memory_semantic.json"]


def tool_seed():
    return json.loads((SEEDS / "mcp_config.mcp_tools.json").read_text(encoding="utf-8"))


def memory_seed():
    return json.loads((SEEDS / "mcp_config.memory_semantic.json").read_text(encoding="utf-8"))


STRATEGY_INDEX_KEYS = [("strategy_key", 1), ("version_seq", -1)]


def fake_memory_client(indexes):
    client = MagicMock()
    collection = client.client.__getitem__.return_value.__getitem__.return_value
    collection.index_information.return_value = indexes
    return client, collection


class FakeCursor(list):
    def limit(self, count):
        return FakeCursor(self[:count])


class FakeListings:
    def __init__(self, documents):
        self.documents = documents
        self.writes = []

    def find(self, query, projection):
        self.query = query
        return FakeCursor(self.documents)

    def bulk_write(self, operations):
        self.writes.extend(operations)


class FakeEmbedder:
    def __init__(self):
        self.calls = []

    async def embed_documents(self, texts):
        self.calls.append((texts, False))
        return [{"vector": [float(len(text))]} for text in texts]

    async def generate_embedding(self, text, is_query=True):
        self.calls.append((text, is_query))
        return {"vector": [float(len(text))]}


class SetupAssetTests(unittest.TestCase):
    def test_tool_seed_has_the_expected_domains(self):
        records = json.loads((SEEDS / "mcp_config.mcp_tools.json").read_text(encoding="utf-8"))
        names = {record["Name"] for record in records}
        self.assertEqual(names, {"AirbnbSearch", "MflixSearch", "shipwreckSearch"})

    def test_every_tool_seed_record_is_named(self):
        records = json.loads((SEEDS / "mcp_config.mcp_tools.json").read_text(encoding="utf-8"))
        self.assertTrue(records)
        self.assertTrue(all(record.get("Name") and isinstance(record.get("tools"), dict) for record in records))

    def test_memory_seed_has_shared_strategies(self):
        records = json.loads((SEEDS / "mcp_config.memory_semantic.json").read_text(encoding="utf-8"))
        self.assertTrue(records)
        self.assertTrue(all(record.get("memory_type") == "strategy" for record in records))
        self.assertTrue(all(record.get("scope") == 0 for record in records))

    def test_setup_entry_point_and_docker_target_exist(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("FROM mcp-host AS setup", dockerfile)
        self.assertIn('ENTRYPOINT ["dynamic-mcp", "setup"]', dockerfile)
        self.assertNotIn("COPY setup", dockerfile)
        self.assertIn("profiles: [\"setup\"]", compose)

    def test_setup_and_host_share_the_published_image_and_tests_need_the_dev_profile(self):
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        image = "image: ${DYNAMIC_MCP_IMAGE:-ghcr.io/chapmancl/dynamic-context:latest}"
        self.assertEqual(compose.count(image), 2)
        self.assertIn('entrypoint: ["dynamic-mcp", "setup"]', compose)
        tests_service = compose.split("package-tests:")[1].split("\n\n")[0]
        self.assertIn('profiles: ["dev"]', tests_service)

    def test_host_runs_the_serve_command_without_settings_modules(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('CMD ["dynamic-mcp", "serve"]', dockerfile)
        self.assertNotIn("COPY server", dockerfile)
        self.assertNotIn("PYTHONPATH", dockerfile + compose)
        self.assertNotIn("./config", compose)
        self.assertIn("env_file", compose)
        self.assertIn("AWS_ACCESS_KEY_ID", compose)

    def test_cloud_extra_is_selectable_for_host_and_setup_builds(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        deps_stage = dockerfile.split("FROM python:3.12-slim AS wheel")[0]
        self.assertIn("ARG CLOUD_EXTRA=aws", deps_stage)
        self.assertIn("['optional-dependencies']", deps_stage)
        self.assertEqual(dockerfile.count("FROM deps AS "), 2)
        # 2 core installs (package-tests, mcp-host) + 1 conditional addon-wheels install in mcp-host.
        self.assertEqual(dockerfile.count("pip install --no-cache-dir --no-deps"), 3)
        self.assertEqual(compose.count("CLOUD_EXTRA: ${CLOUD_EXTRA:-aws}"), 2)

    def test_removed_settings_modules_are_not_mentioned(self):
        removed = ("SETTINGS_MODULE", "local_settings", "AWS_settings", "mongo_mcp.py", "mongo_mcp:app")
        template = importlib.resources.files("dynamic_mcp") / "env.example"
        for path in (ROOT / "Dockerfile", ROOT / "docker-compose.yml", template):
            text = path.read_text(encoding="utf-8")
            self.assertEqual([name for name in removed if name in text], [], path.name)
        source = importlib.resources.files("dynamic_mcp.setup") / "__init__.py"
        self.assertNotIn("SETTINGS_MODULE", source.read_text(encoding="utf-8"))

    def test_module_dry_run_prints_the_planned_phases(self):
        result = subprocess.run(
            [sys.executable, "-m", "dynamic_mcp.setup", "--dry-run"], capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = {"phases": ["collections", "regular_indexes", "vector_indexes"], "dry_run": True}
        self.assertEqual(result.stdout.strip(), json.dumps(expected, indent=2))

    def test_main_takes_its_arguments_from_the_caller(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            setup.main(["--dry-run", "--load-tools", "--seed-agent"])
        self.assertEqual(json.loads(output.getvalue()), {
            "phases": ["collections", "regular_indexes", "vector_indexes", "mcp_tools_seed", "agent_identity"],
            "dry_run": True,
        })

    def test_both_seed_files_load_from_the_installed_package(self):
        self.assertEqual(sorted(path.name for path in SEEDS.iterdir()), SEED_NAMES)
        self.assertEqual(len(setup.load_seed("mcp_config.mcp_tools.json")), 3)
        self.assertEqual(len(setup.load_seed("mcp_config.memory_semantic.json")), 13)

    def test_seed_files_do_not_contain_literal_credentials(self):
        forbidden = ("mongodb+srv://", "mongodb://", "AKIA", "ASIA", "AUTH_TOKEN", "MONGO_PASSWORD")
        for name in SEED_NAMES:
            text = (SEEDS / name).read_text(encoding="utf-8")
            self.assertFalse(any(marker in text for marker in forbidden), name)

    def test_every_seeded_function_passes_the_builder_validation(self):
        registry = builtin_registry()
        functions = {
            f"{record['Name']}.{name}": config
            for record in tool_seed() for name, config in record["tools"].items() if name.startswith("fn_")
        }
        self.assertEqual(sorted(functions), [
            "AirbnbSearch.fn_airbnb_price_map",
            "shipwreckSearch.fn_shipwreck_hazard_map",
            "shipwreckSearch.fn_shipwrecks_by_hazard",
        ])
        for name, config in functions.items():
            errors, _ = validate_function_config(config, registry)
            self.assertEqual(errors, [], name)
            self.assertEqual((config["stage"], config["published_version_seq"]), ("prod", config["version_seq"]), name)

    def test_functions_named_by_seeded_strategies_are_in_the_tool_seed(self):
        available = {f"{record['Name']}_{name}" for record in tool_seed() for name in record["tools"]}
        strategies = json.loads((SEEDS / "mcp_config.memory_semantic.json").read_text(encoding="utf-8"))
        named = {
            tool for record in strategies for tool in (record.get("payload") or {}).get("tools") or []
            if "_fn_" in tool
        }
        self.assertEqual(named - available, set())

    def test_airbnb_seed_tools_search_the_index_and_field_setup_creates(self):
        airbnb = next(record for record in tool_seed() if record["Name"] == "AirbnbSearch")
        searches = [airbnb["tools"]["vector_search"]]
        searches += [
            step for config in airbnb["tools"].values() for step in config.get("steps", [])
            if step.get("uses") == "vector_search"
        ]
        self.assertEqual(len(searches), 2)
        for search in searches:
            self.assertEqual(
                (search["index"], search["vector_path"]), (setup.AIRBNB_VECTOR_INDEX, setup.AIRBNB_VECTOR_FIELD)
            )

    def test_airbnb_text_keeps_descriptive_fields_only(self):
        listing = {"name": "Loft", "summary": "", "address": {"market": "Porto"}, "price": 5}
        self.assertEqual(setup.airbnb_text(listing), "name: Loft address: market: Porto")

    def test_airbnb_embedding_writes_document_vectors_for_listings_without_one(self):
        listings = FakeListings([{"_id": number, "name": f"Home {number}"} for number in (1, 2, 3)])
        embedder = FakeEmbedder()

        result = asyncio.run(setup.embed_airbnb_listings(listings, embedder, batch_size=2))

        self.assertEqual(result, {"embedded": 3})
        self.assertEqual(listings.query, {"embedding": {"$exists": False}})
        self.assertEqual([(len(texts), is_query) for texts, is_query in embedder.calls], [(2, False), (1, False)])
        self.assertEqual(listings.writes[0], UpdateOne({"_id": 1}, {"$set": {"embedding": [12.0]}}))
        self.assertEqual(len(listings.writes), 3)

    def test_airbnb_embedding_stops_at_the_limit(self):
        listings = FakeListings([{"_id": number, "name": "Home"} for number in range(5)])
        result = asyncio.run(setup.embed_airbnb_listings(listings, FakeEmbedder(), limit=2))
        self.assertEqual(result, {"embedded": 2})

    def test_every_seeded_strategy_has_its_own_key_and_version(self):
        pairs = [(record["strategy_key"], record["version_seq"]) for record in memory_seed()]
        self.assertEqual(len(pairs), 13)
        self.assertEqual(len(set(pairs)), len(pairs))

    def test_strategies_named_by_master_instructions_are_in_the_seed(self):
        strategies = {record["strategy_key"]: record for record in memory_seed()}
        named = set(re.findall(r'name="([a-z_]+)"', strategies["master_instructions"]["content"]))
        self.assertIn("ooda_execution_loop", named)
        self.assertEqual(named - set(strategies), set())

    def test_seed_records_without_a_vector_are_embedded_as_documents(self):
        records = [{"content": "abc"}, {"content": "hello"}]
        embedder = FakeEmbedder()
        setup.embed_seed_records(records, embedder)
        self.assertEqual([record["embedding"] for record in records], [[3.0], [5.0]])
        self.assertEqual(embedder.calls, [("abc", False), ("hello", False)])

    def test_strategy_index_is_unique_and_sparse_on_key_and_descending_version(self):
        client, collection = fake_memory_client({})
        setup.ensure_regular_indexes(client, SimpleNamespace(memory_db="cfg"))
        collection.create_index.assert_any_call(
            STRATEGY_INDEX_KEYS, unique=True, sparse=True, name="memory_strategy_version_unique"
        )

    def test_an_existing_index_on_the_strategy_keys_is_kept(self):
        client, collection = fake_memory_client({"mine": {"key": STRATEGY_INDEX_KEYS, "sparse": True}})
        setup.ensure_regular_indexes(client, SimpleNamespace(memory_db="cfg"))
        created = [call.args[0] for call in collection.create_index.call_args_list]
        self.assertNotIn(STRATEGY_INDEX_KEYS, created)


if __name__ == "__main__":
    unittest.main()
