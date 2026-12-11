"""MCP_REMOTE_MODULES: parsing, the tool lists fetched from other pods, and where calls to them go."""

import logging
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dynamic_mcp import remote_modules

ROOT = "http://internal-lb"
FILES_TOOLS = {"tools": [{"toolSpec": {"name": "list_files", "description": "List.", "inputSchema": {"json": {}}}}], "count": 1}


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class FakeHttp:
    """Stands in for httpx.AsyncClient: scripted replies by URL, and a record of every request."""

    def __init__(self, replies):
        self.replies = replies
        self.requests = []

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        self.requests.append((url, headers["Authorization"]))
        reply = self.replies[url]
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: reply)


class ParseTests(unittest.TestCase):
    def test_a_bare_name_is_served_at_the_root_and_a_named_url_at_its_own(self):
        self.assertEqual(
            remote_modules.parse("files, reports=https://reports.example/", ROOT + "/"),
            {"files": ROOT, "reports": "https://reports.example"},
        )

    def test_nothing_set_means_no_remote_modules(self):
        self.assertEqual(remote_modules.parse("", ""), {})
        self.assertEqual(remote_modules.parse(" , ", ROOT), {})

    def test_a_malformed_entry_is_refused(self):
        for text in ("1files", "fi_les", "files=", "files=ftp://x", "files=not a url", "=http://x"):
            with self.subTest(text):
                with self.assertRaisesRegex(ValueError, "MCP_REMOTE_MODULES entry"):
                    remote_modules.parse(text, ROOT)

    def test_a_bare_name_with_no_root_is_refused(self):
        with self.assertRaisesRegex(ValueError, "'files' with no base URL, and MONGO_MCP_ROOT is not set"):
            remote_modules.parse("files", "")
        self.assertEqual(remote_modules.parse("files=http://x", ""), {"files": "http://x"})

    def test_a_name_listed_twice_is_refused(self):
        with self.assertRaisesRegex(ValueError, "'files' more than once"):
            remote_modules.parse("files,files=http://x", ROOT)


class BaseUrlTests(unittest.TestCase):
    def test_only_configured_modules_have_a_base_url(self):
        env = {"MCP_REMOTE_MODULES": "files,reports=https://reports.example", "MONGO_MCP_ROOT": ROOT}
        with patch.dict(os.environ, env):
            self.assertEqual(remote_modules.base_url_for("files"), ROOT)
            self.assertEqual(remote_modules.base_url_for("reports"), "https://reports.example")
            self.assertIsNone(remote_modules.base_url_for("memory"))

    def test_nothing_is_configured_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(remote_modules.base_url_for("files"))

    def test_a_malformed_setting_routes_nothing_here_because_startup_refuses_it(self):
        with patch.dict(os.environ, {"MCP_REMOTE_MODULES": "files"}, clear=True):
            self.assertIsNone(remote_modules.base_url_for("files"))


class ToolListTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        remote_modules.clear_cache()
        self.addCleanup(remote_modules.clear_cache)
        self.clock = Clock()
        clock = patch.object(remote_modules, "_clock", self.clock)
        clock.start()
        self.addCleanup(clock.stop)

    def serve(self, replies):
        http = FakeHttp(replies)
        patcher = patch.object(remote_modules, "_client", http)
        patcher.start()
        self.addCleanup(patcher.stop)
        return http

    async def test_tools_are_prefixed_and_fetched_with_the_callers_token(self):
        http = self.serve({f"{ROOT}/files/llm_tools": FILES_TOOLS})
        specs = await remote_modules.tools("files", ROOT, "caller-jwt")
        self.assertEqual([spec["toolSpec"]["name"] for spec in specs], ["files_list_files"])
        self.assertEqual(http.requests, [(f"{ROOT}/files/llm_tools", "Bearer caller-jwt")])

    async def test_the_list_is_cached_per_module_for_300_seconds(self):
        http = self.serve({f"{ROOT}/files/llm_tools": FILES_TOOLS})
        await remote_modules.tools("files", ROOT, "jwt")
        self.clock.now += 299
        await remote_modules.tools("files", ROOT, "other-jwt")
        self.assertEqual(len(http.requests), 1)
        self.clock.now += 2
        await remote_modules.tools("files", ROOT, "jwt")
        self.assertEqual(len(http.requests), 2)

    async def test_a_caller_changing_a_returned_list_does_not_change_the_cache(self):
        self.serve({f"{ROOT}/files/llm_tools": FILES_TOOLS})
        first = await remote_modules.tools("files", ROOT, "jwt")
        first[0]["toolSpec"]["name"] = "changed"
        again = await remote_modules.tools("files", ROOT, "jwt")
        self.assertEqual(again[0]["toolSpec"]["name"], "files_list_files")

    async def test_an_unreachable_module_is_left_out_with_one_warning_and_not_cached(self):
        http = self.serve({f"{ROOT}/files/llm_tools": ConnectionError("refused")})
        with self.assertLogs("dynamic_mcp.remote_modules", logging.WARNING) as logs:
            self.assertEqual(await remote_modules.tools("files", ROOT, "jwt"), [])
        self.assertEqual(len(logs.records), 1)
        self.assertNotIn("jwt", logs.output[0])
        http.replies[f"{ROOT}/files/llm_tools"] = FILES_TOOLS
        self.assertEqual(len(await remote_modules.tools("files", ROOT, "jwt")), 1)

    async def test_toolspecs_combine_every_configured_module_and_skip_the_failing_one(self):
        self.serve({
            f"{ROOT}/files/llm_tools": FILES_TOOLS,
            "https://reports.example/reports/llm_tools": TimeoutError("slow"),
        })
        env = {"MCP_REMOTE_MODULES": "files,reports=https://reports.example", "MONGO_MCP_ROOT": ROOT}
        with patch.dict(os.environ, env), self.assertLogs("dynamic_mcp.remote_modules", logging.WARNING):
            specs = await remote_modules.toolspecs("jwt")
        self.assertEqual([spec["toolSpec"]["name"] for spec in specs], ["files_list_files"])

    async def test_without_remote_modules_or_a_token_nothing_is_fetched(self):
        http = self.serve({})
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(await remote_modules.toolspecs("jwt"), [])
        with patch.dict(os.environ, {"MCP_REMOTE_MODULES": "files", "MONGO_MCP_ROOT": ROOT}, clear=True):
            self.assertEqual(await remote_modules.toolspecs(""), [])
        self.assertEqual(http.requests, [])


if __name__ == "__main__":
    unittest.main()
