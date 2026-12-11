"""Base class for tool modules: one group of MCP tools mounted at /<mount>/mcp."""

import copy
import inspect
import logging
import traceback
from abc import ABC, abstractmethod
from typing import Annotated, Any, Callable, ClassVar, Dict, List, Optional

from fastapi import Depends, FastAPI
from fastmcp import FastMCP

from ..addon import AddonInfo, CheckResult
from ..tool_gate import SERVER_ARGUMENTS, ToolGateMiddleware

logger = logging.getLogger(__name__)


def _accepts(fn, name: str) -> bool:
    """Whether ``fn`` takes a keyword argument called ``name`` (or any keyword arguments)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
    return name in params or any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


class ToolModule(ABC):
    """A group of MCP tools. Subclass it, set ``info``, and add tools in ``register_tools``.

    The module's gate only passes tools it exposed, so a tool registered straight on
    ``self.mcp`` without ``self.tool()`` or ``self.expose()`` is neither listed nor callable.
    """

    info: ClassVar[Optional[AddonInfo]] = None  # the contract; see dynamic_mcp.addon
    name = ""  # the key that enables this module in MCP_MODULES; set from info
    requires = ()  # names of modules that must be enabled alongside this one

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if isinstance(cls.__dict__.get("info"), AddonInfo):
            cls.name = cls.info.name
            cls.requires = tuple(cls.info.requires)

    def __init__(self):
        self.mount = self.name  # URL prefix, and the '<mount>_' prefix on tool names
        self.allowed: set = set()  # tool names served over MCP
        self.dispatch: Dict[str, Callable] = {}  # tools callable in-process by name
        self.route_docs: List[str] = []  # lines advertised by GET /

    def setup(self, server) -> None:
        """Build this module's MCP server. Called once by DynamicMCPServer."""
        self.server = server
        self.mcp = self.create_mcp()
        self.mcp.add_middleware(self.create_gate())
        self.register_tools()
        self.http_app = self.mcp.http_app(path="/mcp", stateless_http=True, host_origin_protection=False)

    def create_mcp(self) -> FastMCP:
        return FastMCP(f"{self.mount}-server", auth=self.server.auth)

    def create_gate(self):
        return ToolGateMiddleware(self.mount, allowed=lambda tool_name: tool_name in self.allowed)

    @abstractmethod
    def register_tools(self) -> None:
        """Add this module's tools, normally with the ``self.tool()`` decorator."""

    def check(self, settings) -> List[CheckResult]:
        """Checks for ``dynamic-mcp check``: connectivity and settings this module needs. Nothing by default."""
        return []

    def tool(self, name: Optional[str] = None, **kwargs):
        """Decorator: register a tool on this module's MCP server and expose it."""
        register = self.mcp.tool(name=name, **kwargs)

        def decorator(fn):
            registered = register(fn)
            self.expose({name or fn.__name__: getattr(registered, "fn", registered)})
            return registered

        return decorator

    def expose(self, tools: Dict[str, Callable], in_process: bool = True) -> None:
        """Let already-registered tools through the gate and, by default, in-process calls."""
        self.allowed.update(tools)
        if in_process:
            self.dispatch.update(tools)

    def toolspecs(self) -> List[Dict[str, Any]]:
        """Bedrock toolSpec dicts (bare tool names) for LLM tool catalogs; none by default."""
        return []

    def catalog(self) -> List[Dict[str, Any]]:
        """This module's toolSpecs as they appear in a sub-agent catalog: '<mount>_<tool>'."""
        specs = copy.deepcopy(self.toolspecs())
        for spec in specs:
            spec["toolSpec"]["name"] = f"{self.mount}_{spec['toolSpec']['name']}"
        return specs

    def prepare_call(self, token, tool_name: str, kwargs: dict) -> dict:
        """Adjust the arguments of an in-process call (for example, pass the token on)."""
        return kwargs

    async def call(self, token, tool_name: str, arguments: dict) -> Any:
        """Run one of this module's tools in-process, without an HTTP round trip."""
        fn = self.dispatch.get(tool_name)
        if fn is None:
            return {"error": f"Unknown tool: {tool_name}"}
        try:
            kwargs = {key: value for key, value in arguments.items() if key not in SERVER_ARGUMENTS}
            return await fn(**self.prepare_call(token, tool_name, kwargs))
        except Exception as e:
            logger.error(f"Tool handler error for {tool_name}: {e}")
            logger.debug("".join(traceback.format_exception(None, e, e.__traceback__)))
            return {"error": f"Error executing {tool_name}: {str(e)}"}

    def add_routes(self, app: FastAPI) -> None:
        """Add this module's HTTP routes; by default, toolSpec discovery at /<mount>/llm_tools."""
        server = self.server

        @app.get(f"/{self.mount}/llm_tools")
        async def llm_tools(token: Annotated[str, Depends(server.require_token)]) -> Dict[str, Any]:
            """Returns preformatted Bedrock toolSpec JSON for this module's tools."""
            tools = self.toolspecs()
            return {"tools": tools, "count": len(tools)}

    def endpoints(self, refresh: bool = False) -> List[str]:
        """Endpoint names this module contributes to service discovery."""
        return [self.mount]

    async def health(self, token) -> Optional[Dict[str, Any]]:
        """This module's GET /health report, or None to leave it to another module."""
        return None

    async def startup(self) -> None:
        """Runs once inside the app lifespan, after the MCP servers have started."""
