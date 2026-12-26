"""Self-managed MongoDB (mongodb:// URLs) and the optional LLM (LLM_PROVIDER=none)."""

import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dynamic_mcp import check
from dynamic_mcp.bedrock_client import ServerBedrockClient
from dynamic_mcp.converse_providers import PROVIDERS, create_converse_client
from dynamic_mcp.mongodb_client import MongoDBClient, _target_uri
from dynamic_mcp.settings import Settings

SELF_HOSTED = "mongodb://dellkvm:27017/?replicaSet=rs0&authSource=admin"


def mongo_client(target, auth=None, username="admin", password="p@ss:word/1"):
    settings = SimpleNamespace(
        mcp_config_db="cfg", mcp_config_col="tools",
        get_mongo_credentials=lambda: {"username": username, "password": password, "mongoUrl": target},
        mongo_url=lambda: target,
    )
    if auth is not None:
        settings.MONGO_AUTH = auth
    return MongoDBClient(settings)


class TargetUriTests(unittest.TestCase):
    def test_a_host_alone_still_builds_an_srv_uri(self):
        self.assertEqual(_target_uri("cluster0.example.net", "", None), "mongodb+srv://cluster0.example.net/")

    def test_a_mongodb_url_keeps_its_hosts_and_query_and_gets_the_credentials(self):
        uri = mongo_client(SELF_HOSTED).get_mongo_uri()
        self.assertEqual(uri, "mongodb://admin:p%40ss%3Aword%2F1@dellkvm:27017/?replicaSet=rs0&authSource=admin")

    def test_a_mongodb_url_without_a_query_string_gets_a_clean_slash(self):
        uri = mongo_client("mongodb://dellkvm:27017").get_mongo_uri()
        self.assertEqual(uri, "mongodb://admin:p%40ss%3Aword%2F1@dellkvm:27017/")

    def test_iam_auth_adds_its_mechanism_to_a_mongodb_url(self):
        uri = mongo_client("mongodb://dellkvm:27017/?replicaSet=rs0", auth="aws").get_mongo_uri()
        self.assertEqual(uri, "mongodb://dellkvm:27017/?replicaSet=rs0&authSource=%24external&authMechanism=MONGODB-AWS")
        self.assertNotIn("@", uri)


class SettingsUrlTests(unittest.TestCase):
    def validate(self, url):
        with patch.dict(os.environ, {"MONGO_URL": url, "MONGO_USERNAME": "u", "MONGO_PASSWORD": "p"}, clear=True):
            return check.check_settings(Settings())

    def test_a_mongodb_url_without_credentials_is_accepted(self):
        self.assertEqual(self.validate(SELF_HOSTED)["MONGO_URL"], SELF_HOSTED)

    def test_credentials_inside_the_url_are_refused(self):
        with self.assertRaisesRegex(ValueError, "must not contain credentials"):
            self.validate("mongodb://u:p@dellkvm:27017/")

    def test_an_srv_url_is_refused_and_the_host_form_still_works(self):
        with self.assertRaisesRegex(ValueError, "cluster host only"):
            self.validate("mongodb+srv://cluster0.example.net/")
        self.assertEqual(self.validate("cluster0.example.net")["MONGO_URL"], "cluster0.example.net")


class NoLlmTests(unittest.TestCase):
    def test_provider_none_is_registered_and_builds_no_converse_client(self):
        client, provider = create_converse_client(SimpleNamespace(LLM_PROVIDER="none", LLM_MODEL_ID="x"))
        self.assertIsNone(client)
        self.assertIs(provider, PROVIDERS["none"])

    def test_calling_the_model_without_one_says_so(self):
        client = ServerBedrockClient.__new__(ServerBedrockClient)
        client.converse_client = None
        client.provider = PROVIDERS["none"]
        with self.assertRaisesRegex(RuntimeError, "LLM_PROVIDER=none"):
            asyncio.run(client._invoke_converse({"messages": []}))

    def test_check_reports_a_warning_not_a_failure_when_no_llm_is_configured(self):
        with self.assertRaisesRegex(check.Warn, "no LLM configured"):
            check.check_model(SimpleNamespace(LLM_PROVIDER="none"))


if __name__ == "__main__":
    unittest.main()
