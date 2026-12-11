"""The dynamic-mcp command: init, setup, check and serve."""

import argparse
import importlib.resources
import sys
from pathlib import Path
from typing import Optional

import uvicorn

from . import check as check_command
from . import setup as setup_command


def init(args: argparse.Namespace) -> int:
    from .addon import addon_env_block, installed_addon_infos

    target = Path.cwd() / ".env"
    if target.exists():
        print(f"{target} already exists; not overwriting it.", file=sys.stderr)
        return 1
    template = importlib.resources.files("dynamic_mcp") / "env.example"
    text = template.read_text(encoding="utf-8")
    infos = installed_addon_infos()
    if infos:
        text = text.rstrip("\n") + "\n\n" + addon_env_block(infos)
    target.write_text(text, encoding="utf-8")
    print(f"Wrote {target}. Fill in the values, then run: dynamic-mcp setup")
    return 0


def serve(args: argparse.Namespace) -> int:
    uvicorn.run(
        "dynamic_mcp.server.asgi:create_app", factory=True, host=args.host, port=args.port, access_log=False,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dynamic-mcp", description="Run and set up the dynamic-mcp host")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("init", help="Write a .env template into the current directory")

    commands.add_parser("setup", help="Create MongoDB collections, indexes and seeds (see: dynamic-mcp setup --help)")

    check_parser = commands.add_parser(
        "check", help="Check the settings and credentials, or a running host with --host; never prints secrets",
    )
    check_command.add_arguments(check_parser)

    serve_parser = commands.add_parser("serve", help="Start the MCP host")
    serve_parser.add_argument("--host", default="0.0.0.0")
    serve_parser.add_argument("--port", type=int, default=8000)
    return parser


def main(argv: Optional[list] = None) -> None:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["setup"]:
        setup_command.main(argv[1:])
        return
    args = build_parser().parse_args(argv)
    code = {"init": init, "serve": serve, "check": check_command.run}[args.command](args)
    if code:
        sys.exit(code)
