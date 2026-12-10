"""
dynamic_mcp.agent — the sub-agent loop, the query-function builder
and the external-API readers served by the agent module.
"""

from .prompt_agent import PromptAgent
from .mcp_tools import register_agent_tools, get_agent_bedrock_toolspecs
from .function_builder import register_function_builder_tools, get_function_builder_toolspecs
from .external_api import register_external_api_tools, get_external_api_toolspecs

__all__ = [
    "PromptAgent",
    "register_agent_tools",
    "get_agent_bedrock_toolspecs",
    "register_function_builder_tools",
    "get_function_builder_toolspecs",
    "register_external_api_tools",
    "get_external_api_toolspecs",
]
