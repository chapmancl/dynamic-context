"""The memory module: the memory tools served at /memory/mcp."""

import inspect
from typing import Annotated, Any, Dict, List

from fastapi import Depends, FastAPI
from fastmcp import FastMCP
from starlette.responses import JSONResponse

from .. import __version__ as MCP_VERSION
from ..memory import get_memory_bedrock_toolspecs, register_memory_tools
from .base import ToolModule


def _accepts(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
    return name in params or any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


class MemoryModule(ToolModule):
    """The persistent memory layer. Needs no data domain, so it can run on its own."""

    name = "memory"

    def __init__(self):
        super().__init__()
        self.route_docs = ["GET  /memory/mcp  (memory layer — always available)"]

    def create_mcp(self) -> FastMCP:
        instructions = getattr(self.server.settings, "agent_instructions", None)
        return FastMCP("memory-server", auth=self.server.auth, instructions=instructions or None)

    def register_tools(self) -> None:
        self.expose(register_memory_tools(self.mcp, None, self.server.llm_client, self.server.settings))

    def toolspecs(self) -> List[Dict[str, Any]]:
        return get_memory_bedrock_toolspecs()

    def prepare_call(self, token, tool_name: str, kwargs: dict) -> dict:
        # The memory wrappers derive agent_id from the token; a caller never sets it.
        kwargs.pop("agent_id", None)
        if _accepts(self.dispatch[tool_name], "token"):
            kwargs.setdefault("token", token)
        return kwargs

    def add_routes(self, app: FastAPI) -> None:
        super().add_routes(app)
        server = self.server

        @app.get(f"/{self.mount}/instructions")
        @app.get(f"/{self.mount}/get_instructions")
        async def http_get_memory_instructions(
            token: Annotated[str | None, Depends(server.optional_token)]
        ) -> Dict[str, Any]:
            result = await self.dispatch["get_instructions"]()
            if isinstance(result, dict) and "error" in result:
                return JSONResponse(result, 500)
            return result

        @app.get(f"/{self.mount}/collection_info")
        async def http_get_memory_collection_info(
            token: Annotated[str, Depends(server.require_token)]
        ) -> Dict[str, Any]:
            """Returns module-level description for the memory layer (no collection stats)."""
            return {
                "tool_name": "memory",
                "title": "Mongo Memory Layer",
                "description": "Self-curating persistent memory system with semantic search, graph linking, and shard scan. Always available on every container.",
                "database": getattr(server.settings, "memory_db", "mcp_config"),
                "collections": ["memory_episodic", "memory_semantic"],
                "tools": [t["toolSpec"]["name"] for t in get_memory_bedrock_toolspecs()],
                "version": MCP_VERSION,
            }
