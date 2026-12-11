"""The dynamic-mcp command and the ASGI factory behind it."""

import contextlib
import importlib.resources
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from dynamic_mcp import cli
from dynamic_mcp.server import asgi

ENVIRONMENT = {
    "MCP_MODULES": "memory", "MCP_TOOL_NAME": "",
    "MONGO_USERNAME": "user", "MONGO_PASSWORD": "pass", "MONGO_URL": "cluster.example.invalid",
}


def run_command(*args, cwd=None):
    return subprocess.run(["dynamic-mcp", *args], capture_output=True, text=True, cwd=cwd)


class CommandLineTests(unittest.TestCase):
    def test_help_lists_init_setup_and_serve(self):
        result = run_command("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        for command in ("init", "setup", "serve"):
            self.assertIn(command, result.stdout)

    def test_setup_dry_run_matches_the_module_entry_point(self):
        command = run_command("setup", "--dry-run")
        module = subprocess.run(
            [sys.executable, "-m", "dynamic_mcp.setup", "--dry-run"], capture_output=True, text=True,
        )
        self.assertEqual(command.returncode, 0, command.stderr)
        self.assertEqual(command.stdout, module.stdout)

    def test_init_writes_the_packaged_template_into_an_empty_directory(self):
        template = (importlib.resources.files("dynamic_mcp") / "env.example").read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as folder:
            result = run_command("init", cwd=folder)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((Path(folder) / ".env").read_text(encoding="utf-8"), template)

    def test_init_appends_installed_addon_settings(self):
        from dynamic_mcp.addon import AddonInfo, Setting

        info = AddonInfo(name="files", version="0.1", contract_version=1, summary="Files.",
                         settings=(Setting("FILES_BUCKET", "Bucket."),))
        with tempfile.TemporaryDirectory() as folder, patch("dynamic_mcp.addon.installed_addon_infos", return_value=[info]):
            cwd = os.getcwd()
            os.chdir(folder)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.init(SimpleNamespace()), 0)
            finally:
                os.chdir(cwd)
            text = (Path(folder) / ".env").read_text(encoding="utf-8")
        self.assertIn("FILES_BUCKET=  # Bucket.", text)

    def test_init_refuses_to_overwrite_an_existing_env_file(self):
        with tempfile.TemporaryDirectory() as folder:
            env_file = Path(folder) / ".env"
            env_file.write_text("KEEP=1\n", encoding="utf-8")
            result = run_command("init", cwd=folder)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(".env already exists", result.stderr)
            self.assertEqual(env_file.read_text(encoding="utf-8"), "KEEP=1\n")

    def test_env_template_holds_placeholders_only(self):
        template = (importlib.resources.files("dynamic_mcp") / "env.example").read_text(encoding="utf-8")
        for name in ("MONGO_AUTH", "MONGO_USERNAME", "MONGO_PASSWORD", "MONGO_URL", "VOYAGE_API_KEY",
                     "AWS_REGION", "MONGO_CREDS", "MCP_MODULES", "MCP_TOOL_NAME", "MCP_AUTH_ENABLED",
                     "MONGO_MCP_ROOT", "IS_LOCAL", "LOG_LEVEL", "LLM_MODEL_ID", "EMBEDDING_MODEL_ID"):
            self.assertIn(name, template)
        self.assertNotIn("mongodb+srv://", template)


class ServeTests(unittest.TestCase):
    def test_serve_runs_uvicorn_with_the_factory_host_and_port(self):
        with patch("uvicorn.run") as run:
            cli.main(["serve", "--host", "127.0.0.1", "--port", "9000"])
        run.assert_called_once_with(
            "dynamic_mcp.server.asgi:create_app", factory=True, host="127.0.0.1", port=9000, access_log=False,
        )

    def test_serve_defaults_to_all_interfaces_on_port_8000(self):
        with patch("uvicorn.run") as run:
            cli.main(["serve"])
        self.assertEqual((run.call_args.kwargs["host"], run.call_args.kwargs["port"]), ("0.0.0.0", 8000))

    def test_setup_passes_its_remaining_arguments_on(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cli.main(["setup", "--dry-run", "--load-memory"])
        self.assertIn('"memory_seed"', output.getvalue())


class AsgiFactoryTests(unittest.TestCase):
    def test_create_app_builds_the_host_from_environment_settings(self):
        with patch.dict(os.environ, ENVIRONMENT), patch("dynamic_mcp.server.app.ConfigStore"):
            app = asgi.create_app()
        paths = {route.path for route in app.routes}
        self.assertIn("/memory", paths)
        self.assertNotIn("/agent", paths)


if __name__ == "__main__":
    unittest.main()
