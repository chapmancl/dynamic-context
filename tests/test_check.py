"""dynamic-mcp check, with every live call faked, and the setup option that keeps the token off the screen."""

import contextlib
import io
import os
import stat
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from dynamic_mcp import check, setup
from dynamic_mcp.settings import Settings

BASE_ENV = {"MONGO_URL": "cluster0.abcde.mongodb.net", "MONGO_USERNAME": "u", "MONGO_PASSWORD": "pw-secret-1"}


def env(**values):
    return patch.dict(os.environ, values, clear=True)


def run_checker(name, fn):
    lines = []
    checker = check.Checker(lines.append)
    checker.run(name, fn)
    return checker, lines


class OutputTests(unittest.TestCase):
    def test_secrets_tokens_and_account_ids_never_reach_the_output(self):
        with env(VOYAGE_API_KEY="voyage-secret-key"):
            def leaky():
                raise RuntimeError(
                    "key voyage-secret-key token eyJabc.eyJdef.sig-1 arn:aws:iam::111122223333:role/x"
                )

            _checker, lines = run_checker("leak", leaky)
        self.assertEqual(lines, ["FAIL leak: RuntimeError: key *** token <token> arn:aws:iam::<account>:role/x"])

    def test_warnings_pass_and_only_failures_set_the_exit_code(self):
        lines = []
        checker = check.Checker(lines.append)

        def warn():
            raise check.Warn("note")

        checker.run("a", lambda: "fine")
        checker.run("b", warn)
        self.assertEqual(checker.summary(), 0)
        checker.run("c", lambda: 1 / 0)
        self.assertEqual(checker.summary(), 1)
        self.assertEqual(lines[:2], ["PASS a: fine", "WARN b: note"])
        self.assertEqual(lines[-1], "CHECKS 1 pass, 1 warn, 1 fail")


class SettingsCheckTests(unittest.TestCase):
    def check(self, **values):
        with env(**{**BASE_ENV, **values}):
            return run_checker("settings", lambda: check.check_settings(Settings()))[1][0]

    def test_a_connection_string_in_mongo_url_fails(self):
        self.assertIn("FAIL settings: ValueError: MONGO_URL must be the cluster host only",
                      self.check(MONGO_URL="mongodb+srv://u:p@cluster0.abcde.mongodb.net/"))

    def test_an_unknown_model_provider_fails(self):
        self.assertIn("LLM_PROVIDER must be one of", self.check(LLM_PROVIDER="aws"))

    def test_variables_that_are_no_longer_read_are_flagged(self):
        line = self.check(SETTINGS_MODULE="AWS_settings", CLOUD_PROVIDER="none")
        self.assertTrue(line.startswith("WARN settings:"))
        self.assertIn("['SETTINGS_MODULE', 'CLOUD_PROVIDER']", line)

    def test_a_good_setup_passes_and_names_the_secret_store_without_values(self):
        line = self.check(MONGO_CREDS="https://v.vault.azure.net/secrets/mongo")
        self.assertTrue(line.startswith("PASS settings:"))
        self.assertIn("'MONGO_CREDS': 'azure'", line)
        self.assertNotIn("pw-secret-1", line)

    def test_aws_is_checked_only_when_a_setting_needs_it(self):
        with env(**BASE_ENV, LLM_PROVIDER="grove"):
            self.assertFalse(check.needs_aws(Settings()))
        for values in ({"MONGO_AUTH": "aws"}, {"LLM_PROVIDER": "bedrock"}, {"MONGO_CREDS": "team/mongo"},
                       {"EMBEDDING_MODEL_ID": "amazon.titan-embed-text-v2:0"}):
            with self.subTest(values=values), env(**{**BASE_ENV, "LLM_PROVIDER": "grove", **values}):
                self.assertTrue(check.needs_aws(Settings()))


class EmbeddingCheckTests(unittest.TestCase):
    def test_a_model_with_the_wrong_vector_size_fails(self):
        async def embed(self, text, is_query=True):
            return {"embedding_model": "amazon.titan-embed-text-v1", "vector": [0.0] * 1536}

        with env(**BASE_ENV), patch("dynamic_mcp.embeddings.EmbeddingClient.generate_embedding", embed):
            line = run_checker("embedding", lambda: check.check_embedding(Settings()))[1][0]
        self.assertEqual(
            line, "FAIL embedding: ValueError: amazon.titan-embed-text-v1 returns 1536 dimensions; the vector indexes use 1024",
        )


class ModelCheckTests(unittest.TestCase):
    def check(self, **converse):
        client = MagicMock()
        client.converse = MagicMock(**converse)
        with env(**BASE_ENV, LLM_PROVIDER="anthropic", LLM_MODEL_ID="m", LLM_PROVIDER_API_KEY="model-secret-key"):
            with patch("dynamic_mcp.anthropic_converse.AnthropicConverseClient.from_settings", return_value=client):
                return run_checker("model provider", lambda: check.check_model(Settings()))[1][0]

    @staticmethod
    def answer(*content):
        return {"output": {"message": {"content": list(content)}}, "stopReason": "end_turn", "usage": {}}

    def test_a_failed_model_call_fails_with_its_reason_and_without_the_key(self):
        line = self.check(side_effect=RuntimeError("call failed [401]: bad key model-secret-key"))
        self.assertEqual(line, "FAIL model provider: RuntimeError: call failed [401]: bad key ***")

    def test_an_empty_reply_fails(self):
        for content in ((), ({"text": "  "},)):
            with self.subTest(content=content):
                self.assertEqual(self.check(return_value=self.answer(*content)),
                                 "FAIL model provider: RuntimeError: m returned no text")

    def test_an_answer_passes(self):
        line = self.check(return_value=self.answer({"text": "OK"}))
        self.assertTrue(line.startswith("PASS model provider:"))
        self.assertIn("'reply': 'OK'", line)


def reply(status, body):
    return SimpleNamespace(status_code=status, json=lambda: body, raise_for_status=lambda: None)


class HostCheckTests(unittest.TestCase):
    def run_host(self, routes, calls=None, **kwargs):
        def get(url, headers=None, timeout=None):
            return routes[url.split("8000", 1)[1]]

        async def mcp(base, mount, tool, arguments, token):
            return (calls or {})[(mount, tool)]

        lines = []
        checker = check.Checker(lines.append)
        with patch("httpx.get", get), patch.object(check, "_mcp_call", mcp):
            check.host_checks(checker, "http://host:8000", "eyJa.eyJb.c", **kwargs)
        return lines

    def test_a_refused_token_stops_the_host_checks(self):
        lines = self.run_host({"/health": reply(200, {"status": "healthy"}), "/tools_config": reply(401, {})})
        self.assertEqual(lines[-1], "FAIL token: PermissionError: the host refused the token")
        self.assertEqual(len(lines), 2)

    def test_memory_and_the_data_domain_are_called_through_mcp(self):
        routes = {
            "/health": reply(200, {"status": "healthy", "connected": True}),
            "/tools_config": reply(200, {"available_tools": ["demo", "memory"], "tool_name": "demo"}),
            "/memory/llm_tools": reply(200, {}),
            "/demo/llm_tools": reply(200, {}),
        }
        calls = {
            ("memory", "strategy_recall"): {"count": 1, "strategies": [{"strategy_key": "master_instructions"}]},
            ("demo", "get_collection_info"): {"collection": "items"},
        }
        lines = self.run_host(routes, calls)
        self.assertEqual(lines[2], "PASS memory: {'strategy_recall': 'master_instructions'}")
        self.assertEqual(lines[3], "PASS data domain: {'domain': 'demo', 'get_collection_info': 'ok'}")

    def test_a_host_without_memory_warns_instead_of_failing(self):
        routes = {
            "/health": reply(200, {"status": "healthy"}),
            "/tools_config": reply(200, {"tool_name": "demo"}),
            "/memory/llm_tools": reply(404, {}),
            "/demo/llm_tools": reply(200, {}),
        }
        lines = self.run_host(routes, {("demo", "get_collection_info"): {"x": 1}})
        self.assertEqual(lines[2], "WARN memory: the memory module is not mounted on this host")

    def test_a_domain_served_by_another_pod_is_found_with_the_domain_option(self):
        # /tools_config came from the memory pod; the domain sits behind the same address.
        routes = {
            "/health": reply(200, {"status": "healthy"}),
            "/tools_config": reply(200, {"available_tools": ["memory", "agent"], "tool_name": None}),
            "/memory/llm_tools": reply(200, {}),
            "/demo/llm_tools": reply(200, {}),
        }
        calls = {
            ("memory", "strategy_recall"): {"count": 1, "strategies": [{"strategy_key": "s"}]},
            ("demo", "get_collection_info"): {"x": 1},
        }
        without = self.run_host(routes, calls, strategy="s")
        self.assertEqual(without[3], "WARN data domain: no data domain is mounted on this host; name one with --domain")
        self.assertEqual(without[4], "WARN strategy run s: no data domain is mounted on this host; name one with --domain")
        with_domain = self.run_host(routes, calls, domain="demo")
        self.assertEqual(with_domain[3], "PASS data domain: {'domain': 'demo', 'get_collection_info': 'ok'}")


class DetachedLocalCheckTests(unittest.TestCase):
    """A host with MCP_AUTH_URL has no database, embedding or model client to check."""

    def run_local(self, status):
        lines = []
        with env(MCP_AUTH_URL="http://lb/auth/verify"), patch.object(check, "module_checks"), \
                patch("httpx.post", MagicMock(return_value=SimpleNamespace(status_code=status))) as post, \
                patch.object(check, "check_mongodb") as mongodb, patch.object(check, "check_embedding") as embedding, \
                patch.object(check, "check_model") as model, patch.object(check, "check_aws") as aws:
            checker = check.Checker(lines.append)
            check.local_checks(checker)
        for skipped in (mongodb, embedding, model, aws):
            skipped.assert_not_called()
        return lines, post

    def test_the_database_embedding_and_model_checks_are_skipped_with_a_warning_each(self):
        lines, _ = self.run_local(401)
        warned = [line.split(":", 1)[0] for line in lines if line.startswith("WARN")]
        self.assertEqual(
            warned, ["WARN aws credentials", "WARN secret store", "WARN mongodb", "WARN embedding model", "WARN model provider"]
        )
        self.assertIn("skipped: MCP_AUTH_URL is set", lines[2])

    def test_the_verify_url_must_refuse_a_request_with_no_token(self):
        lines, post = self.run_local(401)
        self.assertEqual(lines[-1], "PASS token check: {'url': 'http://lb/auth/verify', 'without a token': '401'}")
        post.assert_called_once_with("http://lb/auth/verify", timeout=5)

    def test_a_verify_url_that_accepts_it_fails(self):
        lines, _ = self.run_local(200)
        self.assertTrue(lines[-1].startswith("FAIL token check: RuntimeError: http://lb/auth/verify answered HTTP 200"))


class SetupTokenFileTests(unittest.TestCase):
    def test_the_agent_token_goes_to_the_file_and_not_to_the_screen(self):
        identity = {"created": True, "agent_name": "a", "agent_key": "k", "scope": ["read"], "token": "eyJx.eyJy.z"}
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(setup, "load_settings"), patch.object(setup, "MongoDBClient", MagicMock()), \
                patch.object(setup, "ensure_collections", return_value={}), \
                patch.object(setup, "ensure_regular_indexes", return_value={}), \
                patch.object(setup, "ensure_vector_indexes", return_value={}), \
                patch.object(setup, "ensure_agent_identity", return_value=identity), \
                contextlib.redirect_stdout(output):
            path = os.path.join(folder, "token")
            setup.main(["--seed-agent", "--token-file", path])
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "eyJx.eyJy.z\n")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertNotIn("eyJx.eyJy.z", output.getvalue())
        self.assertIn(f"agent token written to {path}", output.getvalue())


if __name__ == "__main__":
    unittest.main()
