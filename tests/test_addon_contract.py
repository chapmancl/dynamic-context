"""The addon contract: load-time validation, the built-in modules, caller identity and .env blocks."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from dynamic_mcp.addon import (
    ADDON_CONTRACT_VERSION, AddonContractError, AddonInfo, Caller, CheckResult, Setting,
    addon_env_block, caller, installed_addon_infos, resolve_module_class, validate_addon,
)
from dynamic_mcp.server import DynamicMCPServer, ToolModule
from dynamic_mcp.server.agent_module import AgentModule
from dynamic_mcp.server.memory_module import MemoryModule
from dynamic_mcp.server.query_module import QueryModule
from dynamic_mcp.testing import check_addon

SETTINGS = {
    "TOOL_NAME": "demo", "IS_LOCAL": True, "aws_region": "us-east-1",
    "LLM_MODEL_ID": "model", "LLM_MAX_ITERATIONS": 1, "mcp_config_db": "cfg",
    "mcp_config_col": "tools", "memory_db": "cfg", "agent_instructions": "be brief",
}


def addon_class(**overrides):
    fields = {"name": "files", "version": "0.1", "contract_version": ADDON_CONTRACT_VERSION, "summary": "Test."}
    fields.update(overrides)
    info = AddonInfo(**fields)
    # info must be in the namespace at class creation, because __init_subclass__ copies name and requires from it.
    return type("Addon", (ToolModule,), {"info": info, "register_tools": lambda self: None})


class ValidateAddonTests(unittest.TestCase):
    def test_a_module_without_info_is_refused(self):
        class Bare(ToolModule):
            def register_tools(self):
                pass

        with self.assertRaisesRegex(AddonContractError, "declares no AddonInfo"):
            validate_addon(Bare)

    def test_a_different_contract_version_is_refused(self):
        with self.assertRaisesRegex(AddonContractError, "targets addon contract 2"):
            validate_addon(addon_class(contract_version=2))

    def test_a_name_with_an_underscore_is_refused(self):
        with self.assertRaisesRegex(AddonContractError, "letters and digits"):
            validate_addon(addon_class(name="my_addon"))

    def test_a_name_that_differs_from_the_entry_point_is_refused(self):
        with self.assertRaisesRegex(AddonContractError, "declares the name 'files'"):
            validate_addon(addon_class(), "other")

    def test_an_unset_required_setting_is_refused(self):
        cls = addon_class(settings=(Setting("ADDON_TEST_BUCKET", "Bucket name.", required=True),))
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ADDON_TEST_BUCKET", None)
            with self.assertRaisesRegex(AddonContractError, "needs ADDON_TEST_BUCKET"):
                validate_addon(cls)

    def test_a_valid_addon_returns_its_info(self):
        self.assertEqual(validate_addon(addon_class(), "files").name, "files")


class HostValidationTests(unittest.TestCase):
    def test_the_host_refuses_an_added_module_without_info(self):
        class Bare(ToolModule):
            name = "bare"

            def register_tools(self):
                pass

        server = DynamicMCPServer(SimpleNamespace(**SETTINGS), modules=[])
        server.add_module(Bare())
        with self.assertRaises(AddonContractError):
            server._load_modules()


class BuiltInConformanceTests(unittest.TestCase):
    def test_every_built_in_module_passes_the_contract(self):
        for cls, name in ((QueryModule, "query"), (MemoryModule, "memory"), (AgentModule, "agent")):
            with self.subTest(module=name):
                self.assertEqual(check_addon(cls).name, name)

    def test_the_agent_module_declares_memory_as_required(self):
        self.assertEqual(AgentModule.info.requires, ("memory",))

    def test_built_in_names_resolve_without_entry_points(self):
        self.assertIs(resolve_module_class("memory"), MemoryModule)


class CheckAddonTests(unittest.TestCase):
    def test_a_requires_mismatch_is_reported(self):
        cls = addon_class(requires=("memory",))
        cls.requires = ()
        with self.assertRaisesRegex(AddonContractError, "requires"):
            check_addon(cls)

    def test_a_class_that_is_not_a_module_is_refused(self):
        with self.assertRaises(AddonContractError):
            check_addon(object)


class EntryPointAddonTests(unittest.TestCase):
    def test_an_installed_addon_is_listed_with_its_info(self):
        cls = addon_class(name="files", settings=(Setting("FILES_BUCKET", "Bucket."),))
        fake = SimpleNamespace(name="files", load=lambda: cls)
        with patch("dynamic_mcp.addon.entry_points", return_value=[fake]):
            infos = installed_addon_infos()
        self.assertEqual([info.name for info in infos], ["files"])
        block = addon_env_block(infos)
        self.assertIn("FILES_BUCKET=  # Bucket.", block)
        self.assertIn("# Addon files 0.1", block)

    def test_no_addons_installed_adds_nothing_to_init(self):
        with patch("dynamic_mcp.addon.entry_points", return_value=[]):
            self.assertEqual(installed_addon_infos(), [])


class CheckResultTests(unittest.TestCase):
    def test_only_pass_warn_and_fail_are_statuses(self):
        self.assertEqual(CheckResult("x", "PASS").status, "PASS")
        with self.assertRaises(ValueError):
            CheckResult("x", "OK")


class CallerTests(unittest.TestCase):
    def test_a_token_dict_gives_the_caller_identity(self):
        who = caller({"agent_key": "k1", "agent_name": "tester", "scope": ["invoke"]})
        self.assertEqual(who, Caller("k1", "tester", ("invoke",)))

    def test_a_missing_scope_is_refused(self):
        who = caller({"agent_key": "k1", "scope": []})
        with self.assertRaisesRegex(PermissionError, "'invoke' scope"):
            who.require("invoke")

    def test_no_identity_is_refused(self):
        with self.assertRaises(PermissionError):
            caller({})


if __name__ == "__main__":
    unittest.main()
