import json
import os
import sys
import tempfile
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

from dynamic_mcp.settings import Settings, load_settings

NONE_CREDS = {
    "MONGO_USERNAME": "user-x",
    "MONGO_PASSWORD": "pw-secret-x",
    "MONGO_URL": "cluster0.abcde.mongodb.net",
}


def env(**values):
    return patch.dict(os.environ, values, clear=True)


class SettingsDefaultsTest(unittest.TestCase):
    def test_empty_environment_gives_every_default(self):
        with env():
            s = Settings()
        self.assertEqual(s.aws_region, "us-east-1")
        self.assertEqual(s.TOOL_NAME, "")
        self.assertFalse(s.IS_LOCAL)
        self.assertEqual(s.MONGO_AUTH, "password")
        self.assertEqual(s.EMBEDDING_MODEL_ID, "voyage-4")
        self.assertEqual(s.QUERY_EMBEDDING_MODEL_ID, "voyage-4-lite")
        self.assertEqual(s.RERANK_MODEL_ID, "rerank-2.5")
        self.assertEqual(s.mcp_config_db, "mcp_config")
        self.assertEqual(s.mcp_config_col, "mcp_tools")
        self.assertEqual(s.memory_db, "mcp_config")
        self.assertEqual(s.LLM_MODEL_ID, "global.anthropic.claude-sonnet-4-6")
        self.assertEqual(s.LLM_MAX_ITERATIONS, 15)
        self.assertEqual(s.LLM_PROVIDER, "bedrock")
        self.assertEqual(s.LLM_ENDPOINT, "")
        self.assertEqual(s.LLM_PROVIDER_API_KEY, "")
        self.assertTrue(s.ENABLE_CACHE_POINTS)
        self.assertTrue(s.ENABLE_BEDROCK_CACHING)
        self.assertIsNone(s.CERTIFICATE_PATH)
        self.assertEqual(s.mongo_creds, "")
        self.assertEqual(s.agent_instructions, "")
        self.assertEqual(s.mongo_timeout(), 5000)

    def test_attributes_follow_environment_variables(self):
        with env(
            AWS_REGION="eu-west-1",
            MCP_TOOL_NAME="tool",
            IS_LOCAL="TRUE",
            EMBEDDING_MODEL_ID="titan",
            RERANK_MODEL_ID="rerank-x",
            MCP_CONFIG_DB="db1",
            MCP_CONFIG_COLLECTION="col1",
            MEMORY_DB="mem",
            LLM_MODEL_ID="m",
            LLM_MAX_ITERATIONS="3",
            LLM_PROVIDER="openai",
            LLM_ENDPOINT="https://e",
            LLM_PROVIDER_API_KEY="k",
            ENABLE_CACHE_POINTS="No",
            CERTIFICATE_PATH="/c.pem",
            MONGO_CREDS="secret-name",
            MONGO_TIMEOUT_MS="1234",
        ):
            s = Settings()
            self.assertEqual(s.mongo_timeout(), 1234)
        self.assertEqual(s.aws_region, "eu-west-1")
        self.assertEqual(s.TOOL_NAME, "tool")
        self.assertTrue(s.IS_LOCAL)
        self.assertEqual(s.EMBEDDING_MODEL_ID, "titan")
        self.assertEqual(s.QUERY_EMBEDDING_MODEL_ID, "titan")
        self.assertEqual(s.RERANK_MODEL_ID, "rerank-x")
        self.assertEqual(s.mcp_config_db, "db1")
        self.assertEqual(s.mcp_config_col, "col1")
        self.assertEqual(s.memory_db, "mem")
        self.assertEqual(s.LLM_MAX_ITERATIONS, 3)
        self.assertEqual(s.LLM_PROVIDER, "openai")
        self.assertFalse(s.ENABLE_CACHE_POINTS)
        self.assertTrue(s.ENABLE_BEDROCK_CACHING)
        self.assertEqual(s.CERTIFICATE_PATH, "/c.pem")
        self.assertEqual(s.mongo_creds, "secret-name")

    def test_booleans_accept_one_true_yes_on_in_any_case(self):
        for value in ["1", "true", "TRUE", "Yes", "ON"]:
            with env(IS_LOCAL=value):
                self.assertTrue(Settings().IS_LOCAL, value)
        for value in ["0", "false", "no", "off", ""]:
            with env(IS_LOCAL=value):
                self.assertFalse(Settings().IS_LOCAL, value)

    def test_query_embedding_model_defaults_by_voyage_rule_and_can_be_set(self):
        with env(EMBEDDING_MODEL_ID="voyage-3"):
            self.assertEqual(Settings().QUERY_EMBEDDING_MODEL_ID, "voyage-4-lite")
        with env(EMBEDDING_MODEL_ID="voyage-3", QUERY_EMBEDDING_MODEL_ID="q"):
            self.assertEqual(Settings().QUERY_EMBEDDING_MODEL_ID, "q")

    def test_agent_instructions_read_from_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8") as f:
            f.write("be helpful\n")
        try:
            with env(AGENT_INSTRUCTIONS_FILE=f.name):
                self.assertEqual(Settings().agent_instructions, "be helpful")
        finally:
            os.unlink(f.name)

    def test_agent_instructions_empty_when_file_unreadable(self):
        with env(AGENT_INSTRUCTIONS_FILE="/no/such/file.md"):
            self.assertEqual(Settings().agent_instructions, "")

    def test_load_settings_returns_settings(self):
        with env():
            self.assertIsInstance(load_settings(), Settings)


class EnvironmentCredentialsTest(unittest.TestCase):
    def test_credentials_come_from_environment(self):
        with env(**NONE_CREDS), patch("boto3.client") as client:
            s = Settings()
            creds = s.get_mongo_credentials()
            self.assertEqual(
                creds,
                {"username": "user-x", "password": "pw-secret-x", "mongoUrl": "cluster0.abcde.mongodb.net"},
            )
            self.assertEqual(s.mongo_url(), "cluster0.abcde.mongodb.net")
            client.assert_not_called()

    def test_missing_variables_are_named_without_values(self):
        with env(MONGO_USERNAME="user-x", MONGO_PASSWORD="pw-secret-x"):
            s = Settings()
            with self.assertRaises(ValueError) as ctx:
                s.get_mongo_credentials()
        message = str(ctx.exception)
        self.assertIn("MONGO_URL", message)
        self.assertNotIn("user-x", message)
        self.assertNotIn("pw-secret-x", message)

    def test_construction_does_not_load_credentials(self):
        with env():
            Settings()

    def test_aws_auth_needs_only_the_cluster_host(self):
        with env(MONGO_AUTH="AWS", MONGO_URL="cluster0.abcde.mongodb.net"):
            s = Settings()
            self.assertEqual(
                s.get_mongo_credentials(),
                {"username": None, "password": None, "mongoUrl": "cluster0.abcde.mongodb.net"},
            )
        with env(MONGO_AUTH="aws"), self.assertRaisesRegex(ValueError, "^Missing environment variables: MONGO_URL$"):
            Settings().get_mongo_credentials()

    def test_voyage_key_prefers_environment(self):
        with env(VOYAGE_API_KEY="env-key", **NONE_CREDS):
            self.assertEqual(Settings().mongo_voyage_apikey(), "env-key")
        with env(**NONE_CREDS):
            self.assertIsNone(Settings().mongo_voyage_apikey())


class AwsSecretsManagerTest(unittest.TestCase):
    def _client(self, secret):
        client = MagicMock()
        client.get_secret_value.return_value = {"SecretString": json.dumps(secret)}
        return client

    def test_a_secret_name_is_read_once_in_aws_region_and_mapped(self):
        secret = {"username": "u", "password": "p", "uri": "host.example", "voyageapikey": "vk"}
        client = self._client(secret)
        with env(MONGO_CREDS="team/mongo", AWS_REGION="eu-west-1"), \
                patch("boto3.client", return_value=client) as factory:
            s = Settings()
            first = s.get_mongo_credentials()
            second = s.get_mongo_credentials()
            self.assertEqual(first, {"username": "u", "password": "p", "mongoUrl": "host.example"})
            self.assertEqual(first, second)
            self.assertEqual(s.mongo_voyage_apikey(), "vk")
            factory.assert_called_once_with("secretsmanager", region_name="eu-west-1")
            client.get_secret_value.assert_called_once_with(SecretId="team/mongo")

    def test_an_arn_is_read_in_its_own_region(self):
        arn = "arn:aws:secretsmanager:eu-central-1:111122223333:secret:team/mongo-AbCdEf"
        secret = {"username": "u", "password": "p", "uri": "h"}
        with env(MONGO_CREDS=arn, AWS_REGION="us-east-1"), \
                patch("boto3.client", return_value=self._client(secret)) as factory:
            Settings().get_mongo_credentials()
        factory.assert_called_once_with("secretsmanager", region_name="eu-central-1")

    def test_environment_variables_override_the_secret(self):
        secret = {"username": "u", "password": "p", "uri": "h", "voyageapikey": "vk"}
        with env(MONGO_CREDS="s", VOYAGE_API_KEY="env-key", MONGO_URL="env-host"), \
                patch("boto3.client", return_value=self._client(secret)):
            s = Settings()
            self.assertEqual(s.mongo_voyage_apikey(), "env-key")
            self.assertEqual(s.mongo_url(), "env-host")

    def test_with_iam_auth_the_secret_can_hold_only_the_voyage_key(self):
        with env(MONGO_CREDS="s", MONGO_AUTH="aws", MONGO_URL="host"), \
                patch("boto3.client", return_value=self._client({"voyageapikey": "vk"})):
            s = Settings()
            self.assertEqual(s.get_mongo_credentials(), {"username": None, "password": None, "mongoUrl": "host"})
            self.assertEqual(s.mongo_voyage_apikey(), "vk")

    def test_a_secret_missing_a_field_names_it_without_values(self):
        with env(MONGO_CREDS="s"), patch("boto3.client", return_value=self._client({"uri": "h", "password": "pw-x"})):
            with self.assertRaises(ValueError) as ctx:
                Settings().get_mongo_credentials()
        self.assertEqual(
            str(ctx.exception), "Missing MONGO_USERNAME: set the variable or its field in the MONGO_CREDS secret",
        )

    def test_missing_aws_library_names_the_install_extra(self):
        with env(MONGO_CREDS="secret-name"), patch.dict(sys.modules, {"boto3": None}):
            with self.assertRaises(ImportError) as ctx:
                Settings().get_mongo_credentials()
        self.assertEqual(
            str(ctx.exception),
            'MONGO_CREDS in AWS Secrets Manager needs dynamic-mcp[aws]: pip install "dynamic-mcp[aws]"',
        )


class AzureKeyVaultTest(unittest.TestCase):
    def _azure_modules(self, secret):
        azure = ModuleType("azure")
        azure.__path__ = []
        identity = ModuleType("azure.identity")
        identity.__path__ = []
        keyvault = ModuleType("azure.keyvault")
        keyvault.__path__ = []
        secrets = ModuleType("azure.keyvault.secrets")
        credential = object()
        client = MagicMock()
        client.get_secret.return_value = SimpleNamespace(value=json.dumps(secret))
        identity.DefaultAzureCredential = MagicMock(return_value=credential)
        secrets.SecretClient = MagicMock(return_value=client)
        azure.identity = identity
        azure.keyvault = keyvault
        keyvault.secrets = secrets
        return {
            "azure": azure,
            "azure.identity": identity,
            "azure.keyvault": keyvault,
            "azure.keyvault.secrets": secrets,
        }, credential, client, secrets

    def test_a_secret_url_is_read_once_from_its_vault_and_mapped(self):
        secret = {"username": "u", "password": "p", "uri": "host.example", "voyageapikey": "vk"}
        modules, credential, client, secrets = self._azure_modules(secret)
        with env(MONGO_CREDS="https://team-vault.vault.azure.net/secrets/mongo"), \
                patch.dict(sys.modules, modules), patch("boto3.client") as aws:
            settings = Settings()
            first = settings.get_mongo_credentials()
            second = settings.get_mongo_credentials()
            self.assertEqual(settings.mongo_voyage_apikey(), "vk")
        self.assertEqual(first, {"username": "u", "password": "p", "mongoUrl": "host.example"})
        self.assertEqual(first, second)
        secrets.SecretClient.assert_called_once_with(vault_url="https://team-vault.vault.azure.net", credential=credential)
        client.get_secret.assert_called_once_with("mongo", None)
        aws.assert_not_called()

    def test_a_secret_url_with_a_version_reads_that_version(self):
        modules, _credential, client, _secrets = self._azure_modules({"username": "u", "password": "p", "uri": "h"})
        with env(MONGO_CREDS="https://v.vault.azure.net/secrets/mongo/0123abcd"), patch.dict(sys.modules, modules):
            Settings().get_mongo_credentials()
        client.get_secret.assert_called_once_with("mongo", "0123abcd")

    def test_a_vault_url_without_a_secret_name_is_refused(self):
        with env(MONGO_CREDS="https://v.vault.azure.net/secrets/"), \
                self.assertRaisesRegex(ValueError, "must be https://<vault>.vault.azure.net/secrets/<name>"):
            Settings().get_mongo_credentials()

    def test_missing_azure_libraries_name_the_install_extra(self):
        with env(MONGO_CREDS="https://v.vault.azure.net/secrets/mongo"), patch.dict(sys.modules, {"azure": None}):
            with self.assertRaises(ImportError) as ctx:
                Settings().get_mongo_credentials()
        self.assertEqual(
            str(ctx.exception),
            'MONGO_CREDS in Azure Key Vault needs dynamic-mcp[azure]: pip install "dynamic-mcp[azure]"',
        )


if __name__ == "__main__":
    unittest.main()
