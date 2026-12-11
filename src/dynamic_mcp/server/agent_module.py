"""The agent module: sub-agent orchestration, the query-function builder and external-API tools."""

from typing import Any, Dict, List

from .. import __version__ as MCP_VERSION
from .. import remote_modules
from ..addon import AddonInfo
from ..agent.external_api import register_external_api_tools
from ..agent.function_builder import register_function_builder_tools
from ..agent.mcp_tools import get_agent_bedrock_toolspecs, register_agent_tools
from ..mongo_mcp_middleware import MongoMCPMiddleware
from .base import ToolModule


class AgentModule(ToolModule):
    """Serves run_prompt, the query-function builder and the external-API readers at /agent/mcp."""

    info = AddonInfo(
        name="agent", version=MCP_VERSION, contract_version=1,
        summary="Sub-agent orchestration, query-function builder and external-API readers.",
        requires=("memory",),
        scopes=("invoke", "fn_define", "fn_publish"),
    )

    def register_tools(self) -> None:
        server = self.server
        # run_prompt is MCP-only: an in-process call would let a sub-agent spawn sub-agents.
        self.expose(
            register_agent_tools(
                self.mcp, server.settings, self.sub_agent_tools,
                server.store.save_llm_conversation, local_call_fn=server.call_prefixed,
                remote_tools_fn=remote_modules.toolspecs,
            ),
            in_process=False,
        )
        self.expose(register_function_builder_tools(
            self.mcp, server.settings, server.store.mongo_client, server.llm_client,
            registry=server.handler_registry(),
        ))
        self.expose(register_external_api_tools(self.mcp, server.settings))

    def sub_agent_tools(self) -> List[Dict[str, Any]]:
        """The tools a sub-agent may be given: this host's, plus every data domain's when none is mounted here."""
        tools = self.server.tool_catalog()
        if "query" not in self.server.modules:
            # Those domains run on other hosts; calls to them go through MONGO_MCP_ROOT.
            tools = [*MongoMCPMiddleware.all_domain_toolspecs(self.server.store.mongo_client), *tools]
        return tools

    def toolspecs(self) -> List[Dict[str, Any]]:
        return get_agent_bedrock_toolspecs()

    def catalog(self) -> List[Dict[str, Any]]:
        blocked = f"{self.mount}_run_prompt"
        return [spec for spec in super().catalog() if spec["toolSpec"]["name"] != blocked]
