from fastmcp.server.middleware.middleware import MiddlewareContext, CallNext
from typing import List, Dict, Any, Optional
import mcp.types as mt    
import logging
import json
import time
import traceback
from .mongodb_client import MongoDBClient
from .tool_gate import ToolGateMiddleware
from .tools import HandlerRegistry, builtin_registry

logger = logging.getLogger(__name__)


SHOW_ONCE = 0
class MongoMCPMiddleware(ToolGateMiddleware):
    """
    Gate for one data domain: loads its tool config from the MongoDB config collection,
    blocks tools that are not in that config, and injects config-driven arguments.
    ``handlers`` supplies the QueryHandler for each config-driven tool (built-ins by default).
    Call load_annotations() before use; the constructor does not connect.
    """
    def __init__(
        self, settings, mongo_client: Optional[MongoDBClient] = None,
        handlers: Optional[HandlerRegistry] = None,
    ):
        super().__init__(settings.TOOL_NAME, allowed=lambda name: name in self.endpoint_tools)
        self._is_local = settings.IS_LOCAL
        logger.info("MongoMCPMiddleware initialized")
        self.mongo_client = mongo_client or MongoDBClient(settings)
        self.handlers = handlers if handlers is not None else builtin_registry()
        self.ANNOTATIONS = None
        self.active_endpoints = [self.endpoint_name]
        self.endpoint_tools = {}
        # Set by register_query_tools: registers a config-driven tool with FastMCP on
        # demand, so a function defined mid-session is dispatchable without a restart.
        self.ensure_tool_registered = None
        
    def load_annotations(self):
        """Load tool annotations from the JSON out of mongo"""        
        global SHOW_ONCE
        try:
            if self.mongo_client.sync_connect_to_mongodb():
                if SHOW_ONCE < 1:
                    logger.info(f"loading dynamic config for endpoint {self.endpoint_name}")
                # load the config for this specific tool, then we load it for everything so we can return all tools on the shared endpoint 
                # make 2 calls because we need this config regardless of active state 
                doc = self.mongo_client.get_collection().find_one({"Name": self.endpoint_name})    
                self.ANNOTATIONS = doc
                self.endpoint_tools = self.ANNOTATIONS.get('tools', {})
                #### load all active endpoints to return configs
                if self._is_local:
                    if SHOW_ONCE < 1:                    
                        logger.info(f"Running in local mode, loading only the current endpoint config for {self.endpoint_name}")
                        SHOW_ONCE += 1
                else:
                    self.active_endpoints = list(self.mongo_client.get_collection().distinct("Name",{ "active": True}))
                    if SHOW_ONCE < 1:                    
                        logger.info(f"Running in dynamic mode, loading all available endpoint configs for endpoints: {self.active_endpoints}")
                        SHOW_ONCE += 1

                return doc
        except ConnectionError as ce:
            logger.error(f"MongoDB connection error while loading annotations for endpoint {self.endpoint_name}. check IP whitelist, networking etc.:\r\n {ce}")
            return None
        except Exception as e:
            logger.error(f"Failed to load annotations for endpoint {self.endpoint_name}:\r\n {e}")
            return None

    def refresh_active_endpoints(self) -> list:
        """Re-query active endpoints from MongoDB so newly activated entries are picked up."""
        if self._is_local:
            return self.active_endpoints
        try:
            if self.mongo_client.sync_connect_to_mongodb():
                self.active_endpoints = list(
                    self.mongo_client.get_collection().distinct("Name", {"active": True})
                )
        except Exception as e:
            logger.error(f"Failed to refresh active endpoints: {e}")
        return self.active_endpoints

    _PYTHON_TO_JSON_SCHEMA_TYPE = {
        "str": "string",
        "int": "integer",
        "float": "number",
        "bool": "boolean",
        "list": "array",
        "List": "array",
        "dict": "object",
        "Dict": "object",
    }

    @classmethod
    def _python_type_to_json_schema(cls, type_str: str) -> str:
        """Map a Python type annotation string (from MongoDB annotations) to a JSON Schema type."""
        if not type_str:
            return "string"
        t = type_str.strip()
        if t.startswith("Optional["):
            t = t[9:-1].strip()
        if t.startswith("List"):
            return "array"
        if t.startswith("Dict"):
            return "object"
        return cls._PYTHON_TO_JSON_SCHEMA_TYPE.get(t, "string")

    @staticmethod
    def _stage_visible(anot: dict, requested_stage: str) -> bool:
        """Return True if a tool config entry is visible for the requested stage.

        Tools carry an optional 'stage' field: 'disabled' | 'dev' | 'prod'. Entries
        without a 'stage' (all legacy/hand-authored tools) are treated as 'prod'.
          - requested 'prod' -> only 'prod' entries.
          - requested 'dev'  -> 'dev' AND 'prod' entries (test the whole set).
          - 'disabled' is never visible.
        """
        stage = (anot.get("stage") or "prod") if isinstance(anot, dict) else "prod"
        if stage == "disabled":
            return False
        if requested_stage == "dev":
            return stage in ("dev", "prod")
        return stage == "prod"

    def build_tools_from_annotations(self, stage: str = "prod") -> List[Dict]:
        """Build Bedrock toolSpec JSON entirely from MongoDB annotations.

        Requires no FastMCP introspection — all tool names, descriptions, parameter
        types, defaults, and required lists come directly from the MongoDB config
        collection. Call this instead of get_llm_tools()/get_formatted_llm_tools()
        wherever you previously needed to first call mcp.get_tools().

        ``stage`` selects which dynamic functions are visible ('prod' default, or
        'dev' to also surface in-development functions).

        Returns:
            List of dicts in Bedrock toolSpec format, ready for LLM consumption.
        """
        self.load_annotations()
        tools_dict = []
        try:
            for tool_name, anot in self.endpoint_tools.items():
                if not self._stage_visible(anot, stage):
                    continue
                description = anot.get("description", f"Tool: {tool_name}")
                returns = anot.get("returns")
                if returns:
                    description += f"\n\nReturns:\n\t{returns}"

                properties = {}
                for p_name, p_info in anot.get("parameters", {}).items():
                    json_type = self._python_type_to_json_schema(p_info.get("type", "str"))
                    prop = {
                        "type": json_type,
                        "description": p_info.get("description", ""),
                    }
                    if "default" in p_info and p_info["default"] is not None:
                        prop["default"] = p_info["default"]
                    properties[p_name] = prop

                tools_dict.append({
                    "toolSpec": {
                        "name": tool_name,
                        "description": description,
                        "inputSchema": {
                            "json": {
                                "type": "object",
                                "properties": properties,
                                "required": anot.get("required", []),
                            }
                        }
                    }
                })
        except Exception as e:
            logger.error(f"Error building tools from annotations: {e}")
        return tools_dict

    def build_tools_from_all_endpoints(self, stage: str = "prod") -> List[Dict]:
        """Build Bedrock toolSpec for ALL active endpoints from MongoDB, with endpoint-name prefix.

        Each tool name is prefixed as '<endpoint_name>_<tool_name>' so the HTTP dispatch
        in _make_mcp_call_fn can split on the first '_' to route to the correct MCP mount.
        Skips the current endpoint's tools — those are already covered by build_tools_from_annotations().
        In local mode, returns only the current endpoint's tools (same as build_tools_from_annotations).

        ``stage`` selects which dynamic functions are visible ('prod' default, 'dev' to
        also surface in-development functions).

        Returns:
            List of dicts in Bedrock toolSpec format with prefixed tool names.
        """
        if self._is_local:
            # Local mode: only one endpoint available; prefix current tools normally.
            tools = []
            for t in self.build_tools_from_annotations(stage=stage):
                t = t.copy()
                t["toolSpec"] = dict(t["toolSpec"])
                t["toolSpec"]["name"] = f"{self.endpoint_name}_{t['toolSpec']['name']}"
                tools.append(t)
            return tools

        return self.all_domain_toolspecs(self.mongo_client, stage)

    @classmethod
    def all_domain_toolspecs(cls, mongo_client, stage: str = "prod") -> List[Dict]:
        """Bedrock toolSpecs of every active data domain in the config, named '<domain>_<tool>'."""
        all_tools = []
        try:
            if not mongo_client.sync_connect_to_mongodb():
                logger.warning("all_domain_toolspecs: could not connect to MongoDB")
                return all_tools
            docs = list(mongo_client.get_collection().find({"active": True}))
            for doc in docs:
                endpoint_name = doc.get("Name", "")
                if not endpoint_name:
                    continue
                endpoint_tools = doc.get("tools", {})
                for tool_name, anot in endpoint_tools.items():
                    if not cls._stage_visible(anot, stage):
                        continue
                    description = anot.get("description", f"Tool: {tool_name}")
                    returns = anot.get("returns")
                    if returns:
                        description += f"\n\nReturns:\n\t{returns}"
                    properties = {}
                    for p_name, p_info in anot.get("parameters", {}).items():
                        json_type = cls._python_type_to_json_schema(p_info.get("type", "str"))
                        prop = {
                            "type": json_type,
                            "description": p_info.get("description", ""),
                        }
                        if "default" in p_info and p_info["default"] is not None:
                            prop["default"] = p_info["default"]
                        properties[p_name] = prop
                    all_tools.append({
                        "toolSpec": {
                            "name": f"{endpoint_name}_{tool_name}",
                            "description": description,
                            "inputSchema": {
                                "json": {
                                    "type": "object",
                                    "properties": properties,
                                    "required": anot.get("required", []),
                                }
                            }
                        }
                    })
        except Exception as e:
            logger.error(f"all_domain_toolspecs failed: {e}")
        return all_tools

    def inject_collection_args(self, toolname: str, kwargs: dict) -> dict:
        """Apply a tool's config to a call's arguments, as its handler defines.

        Used by both the FastMCP on_call_tool path and in-process calls, so the injection
        rules live in one place: QueryHandler.prepare. Mutates and returns kwargs.
        """
        tool_cfg = self.endpoint_tools.get(toolname, {})
        if not tool_cfg:
            return kwargs
        handler = self.handlers.handler(tool_cfg.get("handler", toolname))
        if handler is None:
            return kwargs
        return handler.prepare(toolname, tool_cfg, kwargs)

    def _refresh_tool_config(self, tool_name: str) -> Optional[dict]:
        """Read ONE tool's entry from the config in MongoDB and apply it.

        The config changes while the host runs (functions are defined, redefined and
        deleted), so it is read on every call and never cached. When the read fails,
        the entry already loaded is used.
        """
        try:
            if not self.mongo_client.sync_connect_to_mongodb():
                return self.endpoint_tools.get(tool_name)
            doc = self.mongo_client.get_collection().find_one(
                {"Name": self.endpoint_name},
                {f"tools.{tool_name}": 1},
            )
            cfg = ((doc or {}).get("tools") or {}).get(tool_name)
            if cfg is not None:
                self.endpoint_tools[tool_name] = cfg
            else:
                # No longer in the config: drop it so the gate refuses the call.
                self.endpoint_tools.pop(tool_name, None)
            return cfg
        except Exception as e:
            logger.warning("on_call_tool: config read for %r failed (using the loaded entry): %s", tool_name, e)
            return self.endpoint_tools.get(tool_name)

    def authorize_call(self, tool_name: str) -> bool:
        """Allow only tools in this domain's config, which is read first.

        A function defined, changed or deleted on any host is honoured on the next call,
        while raw handler names (e.g. 'vector_search') stay blocked.
        """
        started = time.monotonic()
        cfg = self._refresh_tool_config(tool_name)
        # Register with FastMCP on demand when this container has never seen the tool.
        if cfg and callable(self.ensure_tool_registered):
            self.ensure_tool_registered(tool_name, cfg)
        logger.debug(
            "on_call_tool: config_refresh=%d ms tool=%r",
            int((time.monotonic() - started) * 1000), tool_name,
        )
        return super().authorize_call(tool_name)

    def prepare_arguments(self, tool_name: str, args: dict) -> dict:
        """Inject the config-backed arguments the caller never supplies (collection, index, ...)."""
        return self.inject_collection_args(tool_name, args)

    async def on_list_prompts(self, context, call_next):        
        return await super().on_list_prompts(context, call_next)

    async def on_list_tools(
        self, 
        context: MiddlewareContext[mt.ListToolsRequest], 
        call_next: CallNext[mt.ListToolsRequest, List[mt.Tool]]
    ) -> List[mt.Tool]:
        """Intercept list_tools and apply MongoDB annotation config: descriptions, parameter info, and tool filtering."""
        try:
            result = await call_next(context)

            if not result:
                logger.info("on_list_tools: no tools returned from handler")
                return result

            self.load_annotations()
            remove_tools = []
            for tool in result:
                anot = self.endpoint_tools.get(tool.name)
                if not anot:
                    logger.debug(f"No annotation found for tool '{tool.name}', removing from list")
                    remove_tools.append(tool)
                    continue

                description = anot.get("description", f"Tool: {tool.name}")
                returns = anot.get("returns")
                if returns:
                    description += f"\n\nReturns:\n    {returns}"
                tool.description = description

                if tool.parameters and "properties" in tool.parameters:
                    new_props = {}
                    # Hide what the server injects; the caller must not see or supply it.
                    hidden = {"token", "agent_id"}
                    if anot.get("collection"):
                        hidden.add("collection")
                    handler = self.handlers.handler(anot.get("handler", tool.name))
                    if handler is not None:
                        hidden |= handler.hidden_parameters(anot)
                    for prop_name, prop_val in tool.parameters["properties"].items():
                        if prop_name in hidden:
                            continue
                        new_props[prop_name] = prop_val
                        param_info = anot.get("parameters", {}).get(prop_name, {})
                        if param_info.get("description"):
                            new_props[prop_name]["description"] = param_info["description"]
                    tool.parameters["properties"] = new_props

            for rt in remove_tools:
                result.remove(rt)

            return result

        except Exception as e:
            logger.error(f"ERROR in on_list_tools: {e}")
            traceback.print_exc()
            raise
