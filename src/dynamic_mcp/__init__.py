"""
dynamic_mcp package

MongoDB MCP (Model Context Protocol) server package providing:
- MongoDB search capabilities
- Authentication and middleware
- AWS Bedrock LLM integration
- Configuration management

Main Classes:
- MongoDBQueryServer: Core Mongo Query functionality
- MongoMCPMiddleware: Request middleware, config interactions to/from MongoDB, MCP tool management
- BedrockClient: Base AWS Bedrock LLM client
- ServerBedrockClient: Server-specific Bedrock implementation
- MongoTokenVerifier: JWT token authentication
- MongoDBClient: MongoDB connection management

The ``dynamic_mcp.agent`` subpackage holds the sub-agent loop,
the query-function builder and the external-API readers.

``dynamic_mcp.server`` holds the host (DynamicMCPServer) and ToolModule, the base
class for adding a tool group from another package.
"""

import importlib

# Package version
__version__ = "4.0.1"

# Public name -> submodule. Resolved on first access, so importing dynamic_mcp (or one
# part of it, such as dynamic_mcp.memory) does not import the parts that are not used.
_EXPORTS = {
    "MongoDBQueryServer": ".mongodb_query_provider",
    "MongoMCPMiddleware": ".mongo_mcp_middleware",
    "BedrockClient": ".bedrock_client",
    "ServerBedrockClient": ".bedrock_client",
    "MongoTokenVerifier": ".mongo_token_verifier",
    "MongoDBClient": ".mongodb_client",
    "ConfigStore": ".config_store",
    "DynamicMCPServer": ".server",
    "ToolModule": ".server",
    "AddonInfo": ".addon",
    "AddonContractError": ".addon",
    "ADDON_CONTRACT_VERSION": ".addon",
    "CheckResult": ".addon",
    "Caller": ".addon",
    "Setting": ".addon",
    "caller": ".addon",
    "QueryHandler": ".tools",
    "QueryStep": ".tools",
    "HandlerRegistry": ".tools",
    "register_memory_tools": ".memory",
    "get_memory_bedrock_toolspecs": ".memory",
    "register_query_tools": ".tools",
    "register_agent_tools": ".agent",
    "get_agent_bedrock_toolspecs": ".agent",
    "register_function_builder_tools": ".agent",
    "get_function_builder_toolspecs": ".agent",
    "register_external_api_tools": ".agent",
    "get_external_api_toolspecs": ".agent",
    "get_or_create_agent_identity_and_token": ".token_service",
    "generate_jwt": ".token_service",
    "build_vscode_mcp_config": ".token_service",
    "parse_scope": ".token_service",
    "format_mcp_server_name": ".token_service",
}

__all__ = list(_EXPORTS)


def __getattr__(name):
    submodule = _EXPORTS.get(name)
    if submodule is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(submodule, __name__), name)
