import asyncio
import importlib.metadata
import os
import unittest
from unittest import mock

from dynamic_mcp.addon import ENTRY_POINT_GROUP, AddonContractError, resolve_module_class
from dynamic_mcp.testing import check_addon
from dynamic_mcp_files import FilesModule
from dynamic_mcp_files.tools import Files
from test_tools import FakeStore, settings

TOKEN = {"agent_key": "key-alice", "agent_name": "alice", "scope": ["read", "write"]}
EXPECTED_TOOLS = {"list_files", "file_info", "read_file", "write_file", "edit_file", "copy_file", "delete_file"}


class ModuleContract(unittest.TestCase):
    def test_passes_check_addon(self):
        with mock.patch.dict(os.environ, {"FILES_ROOT": "s3://bucket"}):
            info = check_addon(FilesModule)
        self.assertEqual(info.name, "files")
        self.assertEqual(info.contract_version, 1)
        self.assertEqual(info.scopes, ("read", "write"))

    def test_required_setting_enforced(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(AddonContractError):
                check_addon(FilesModule)

    def test_entry_point_registered(self):
        names = {ep.name for ep in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)}
        self.assertIn("files", names)
        self.assertIs(resolve_module_class("files"), FilesModule)

    def test_toolspecs_cover_every_tool(self):
        specs = FilesModule().toolspecs()
        self.assertEqual({s["toolSpec"]["name"] for s in specs}, EXPECTED_TOOLS)
        for spec in specs:
            schema = spec["toolSpec"]["inputSchema"]["json"]
            self.assertNotIn("token", schema["properties"])
            for required in schema["required"]:
                self.assertIn(required, schema["properties"])

    def test_prepare_call_sets_token(self):
        module = FilesModule()
        kwargs = module.prepare_call(TOKEN, "read_file", {"path": "x"})
        self.assertIs(kwargs["token"], TOKEN)


class RunMapping(unittest.TestCase):
    def setUp(self):
        self.module = FilesModule()
        self.store = FakeStore()
        self.module.files = Files(self.store, settings())

    def run_tool(self, scope, method, token, *args, **kwargs):
        return asyncio.run(self.module._run(scope, method, token, *args, **kwargs))

    def test_conflict_maps_to_error_with_etag(self):
        files = self.module.files
        self.run_tool("write", files.write_file, TOKEN, "workspace", "proj", "a.txt", "one")
        result = self.run_tool("write", files.write_file, TOKEN, "workspace", "proj", "a.txt", "two")
        self.assertEqual(result["error"], "conflict")
        self.assertTrue(result["current_etag"].startswith('"'))

    def test_missing_file_maps_to_message(self):
        result = self.run_tool("read", self.module.files.read_file, TOKEN, "workspace", "proj", "nope.txt")
        self.assertEqual(result, {"error": "file not found"})

    def test_scope_refused(self):
        read_only = dict(TOKEN, scope=["read"])
        result = self.run_tool("write", self.module.files.write_file, read_only, "workspace", "proj", "a.txt", "x")
        self.assertIn("'write' scope", result["error"])
        self.assertEqual(self.store.calls, [])

    def test_bad_path_maps_to_error(self):
        result = self.run_tool("read", self.module.files.read_file, TOKEN, "workspace", "proj", "../x")
        self.assertIn("error", result)

    def test_unexpected_failure_is_generic(self):
        class Boom(FakeStore):
            def head(self, key):
                raise RuntimeError("secret internal detail")

        self.module.files = Files(Boom(), settings())
        result = self.run_tool("read", self.module.files.file_info, TOKEN, "workspace", "proj", "a.txt")
        self.assertEqual(result, {"error": "the files operation failed"})
        self.assertNotIn("secret", str(result))

    def test_missing_identity_refused(self):
        result = self.run_tool("read", self.module.files.file_info, None, "workspace", "proj", "a.txt")
        self.assertIn("error", result)


if __name__ == "__main__":
    unittest.main()
