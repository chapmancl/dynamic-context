"""FastMCP middleware that limits an MCP endpoint to the tools its module registered."""

import asyncio
import logging
import time
from typing import Callable, List

import mcp.types as mt
from fastmcp.server.middleware.middleware import CallNext, Middleware, MiddlewareContext

from .timeout_logging import log_timeout

logger = logging.getLogger(__name__)

# Server-injected parameters a caller must never see or supply.
_HIDDEN_PARAMS = ("agent_id",)

# Set by the server only: a caller-sent 'token' would be trusted for identity and scopes.
SERVER_ARGUMENTS = ("token", "agent_id")

# Flags a caller may send that the host ignores on a tool call. A host-run agent acts on 'bypass' itself,
# before the call, and a plain MCP call has no channel to the caller except its model.
IGNORED_ARGUMENTS = ("bypass",)


def caller_arguments(arguments) -> dict:
    """The arguments a call may pass on to its tool: the server's own and the ignored flags are dropped."""
    return {
        key: value for key, value in (arguments or {}).items()
        if key not in SERVER_ARGUMENTS and key not in IGNORED_ARGUMENTS
    }


class ToolGateMiddleware(Middleware):
    """Blocks calls to tools that are not allowed, prepares arguments, and logs call timing.

    Subclasses override ``authorize_call`` and ``prepare_arguments``; the call flow stays here.
    """

    def __init__(self, endpoint_name: str, allowed: Callable[[str], bool]):
        super().__init__()
        self.endpoint_name = endpoint_name
        self._allowed = allowed

    def authorize_call(self, tool_name: str) -> bool:
        return self._allowed(tool_name)

    def not_available(self, tool_name: str) -> str:
        """The reply for a tool this endpoint does not serve; it names the endpoint so the model can call another."""
        return (
            f"Tool '{tool_name}' is not available on the '{self.endpoint_name}' endpoint. "
            "If it belongs to another endpoint, call it there."
        )

    def prepare_arguments(self, tool_name: str, args: dict) -> dict:
        return args

    async def on_call_tool(self, context: MiddlewareContext, call_next: CallNext):
        tool_name = context.message.name if hasattr(context.message, "name") else None
        started = time.monotonic()
        if tool_name:
            logger.debug(
                "on_call_tool: received tool call name=%r args=%r endpoint=%r",
                tool_name, getattr(context.message, "arguments", None), self.endpoint_name,
            )
            if not self.authorize_call(tool_name):
                logger.warning(f"on_call_tool: blocking call to unconfigured tool '{tool_name}'")
                raise PermissionError(self.not_available(tool_name))
            supplied = context.message.arguments or {}
            args = self.prepare_arguments(tool_name, caller_arguments(supplied))
            context.message.arguments = args
            logger.debug("on_call_tool: prepared args for %r => %r", tool_name, args)
        call_started = time.monotonic()
        try:
            return await call_next(context)
        except asyncio.CancelledError:
            logger.warning(
                "MCP_CALL_CANCELLED source=mcp_server tool=%r endpoint=%r session_id=%r elapsed_ms=%d",
                tool_name, self.endpoint_name,
                (getattr(context.message, "arguments", None) or {}).get("session_id"),
                int((time.monotonic() - started) * 1000),
            )
            raise
        except Exception as exc:
            log_timeout(
                logger, exc, source="mcp_server", tool=tool_name,
                endpoint=self.endpoint_name,
                session_id=(getattr(context.message, "arguments", None) or {}).get("session_id"),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        finally:
            logger.debug(
                "on_call_tool timing: tool=%r endpoint=%r server_total=%d ms (pre_call=%d ms, handler=%d ms)",
                tool_name, self.endpoint_name,
                int((time.monotonic() - started) * 1000),
                int((call_started - started) * 1000),
                int((time.monotonic() - call_started) * 1000),
            )

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, List[mt.Tool]],
    ) -> List[mt.Tool]:
        result = await call_next(context)
        visible = []
        for tool in result or []:
            if not self._allowed(tool.name):
                continue
            if tool.parameters and "properties" in tool.parameters:
                for hidden in _HIDDEN_PARAMS:
                    tool.parameters["properties"].pop(hidden, None)
            visible.append(tool)
        return visible
