"""The data-domain module: config-driven MongoDB query tools for one MCP_TOOL_NAME."""

import asyncio
import copy
import json
import logging
import os
import sys
import time
import traceback
import uuid
from typing import Annotated, Any, Dict, List, Optional

import fastmcp
import mcp.types as mt
from fastapi import Depends, FastAPI, HTTPException, Request
from fastmcp import FastMCP
from starlette.responses import JSONResponse

from .. import __version__ as MCP_VERSION
from .. import remote_modules
from ..addon import AddonInfo
from ..agent.prompt_agent import PromptAgent
from ..bedrock_client import ServerBedrockClient
from ..memory import get_memory_bedrock_toolspecs
from ..mongo_mcp_middleware import MongoMCPMiddleware
from ..mongodb_client import _CAPTURE_LISTENER
from ..mongodb_query_provider import MongoDBQueryServer
from ..tools import register_query_tools
from .base import ToolModule
from .capture import CAPTURE_HEADER, CAPTURE_TOOL_HEADER

logger = logging.getLogger(__name__)


def _request_id(request: Request) -> str:
    """Read request ID from X-Request-ID header; generate a UUID if absent."""
    return request.headers.get("x-request-id") or request.headers.get("mcp-session-id") or str(uuid.uuid4())


class QueryModule(ToolModule):
    """Serves one data domain's tools at /<MCP_TOOL_NAME>/mcp, driven by its MongoDB config."""

    info = AddonInfo(
        name="query", version=MCP_VERSION, contract_version=1,
        summary="One data domain's config-driven MongoDB query tools, named by MCP_TOOL_NAME.",
    )

    def setup(self, server) -> None:
        settings = server.settings
        self.mount = settings.TOOL_NAME
        self.handlers = server.handler_registry()
        self.middleware = MongoMCPMiddleware(
            settings, mongo_client=server.store.mongo_client, handlers=self.handlers,
        )
        self.mongo_server = MongoDBQueryServer(settings)
        self.load_config()
        self.route_docs = [
            f"GET  /{self.mount}/health",
            f"GET  /{self.mount}/collection_info",
            f"GET  /{self.mount}/llm_tools",
            f"GET  /{self.mount}/reset",
            f"POST /{self.mount}/prompt/{{strategy_key}}",
        ]
        super().setup(server)

    def load_config(self) -> None:
        """(Re)load this domain's tool config from MongoDB; exit when it cannot be read."""
        max_attempts = 5
        for attempt in range(1, max_attempts + 1):
            if self.middleware.load_annotations():
                self.mongo_server.set_config(self.middleware.ANNOTATIONS)
                # A reload may point at another cluster or database; reconnect on next use.
                self.mongo_server.reset_connection()
                return
            if attempt < max_attempts:
                wait_seconds = attempt * 5
                logger.error(
                    f"Attempt {attempt}/{max_attempts}: failed to get configuration from MongoDB "
                    f"for '{self.mount}'. Retrying in {wait_seconds}s."
                )
                time.sleep(wait_seconds)
        logger.error(f"Failed to get configuration from MongoDB for '{self.mount}' after {max_attempts} attempts.")
        sys.exit(1)

    def create_mcp(self) -> FastMCP:
        return FastMCP("mongodb-vector-server", auth=self.server.auth)

    def create_gate(self):
        return self.middleware

    def register_tools(self) -> None:
        # Kept as the same dict so functions registered later become callable in-process too.
        self.dispatch = register_query_tools(
            self.mcp, self.mongo_server, self.server.llm_client,
            self.middleware.endpoint_tools, middleware=self.middleware, registry=self.handlers,
        )

    def toolspecs(self) -> List[Dict[str, Any]]:
        return self.middleware.build_tools_from_annotations()

    def catalog(self) -> List[Dict[str, Any]]:
        """Tools of every active data domain, since a sub-agent can reach all of them."""
        try:
            return [copy.deepcopy(tool) for tool in self.middleware.build_tools_from_all_endpoints()]
        except Exception as exc:
            logger.error("tool catalog: failed to load endpoint tools: %s", exc)
            return []

    def sub_agent_tools(self) -> List[Dict[str, Any]]:
        """The tools a sub-agent started here may be given: this host's catalog, plus memory's when it runs elsewhere."""
        tools = self.server.tool_catalog()
        if "memory" not in self.server.modules:
            # Calls to memory then go through MONGO_MCP_ROOT.
            specs = copy.deepcopy(get_memory_bedrock_toolspecs())
            for spec in specs:
                spec["toolSpec"]["name"] = f"memory_{spec['toolSpec']['name']}"
            tools = [*tools, *specs]
        return tools

    async def call(self, token, tool_name: str, arguments: dict) -> Any:
        # The same config read and gate as a call over MCP.
        if not self.middleware.authorize_call(tool_name):
            return {"error": self.middleware.not_available(tool_name)}
        return await super().call(token, tool_name, arguments)

    def prepare_call(self, token, tool_name: str, kwargs: dict) -> dict:
        tool_cfg = self.middleware.endpoint_tools.get(tool_name, {})
        if tool_name == "upsert_document" or tool_cfg.get("handler") == "custom_pipeline":
            kwargs["token"] = token
        return self.middleware.inject_collection_args(tool_name, kwargs)

    def endpoints(self, refresh: bool = False) -> List[str]:
        if refresh:
            return self.middleware.refresh_active_endpoints()
        return self.middleware.active_endpoints

    async def health(self, token) -> Optional[Dict[str, Any]]:
        settings = self.server.settings
        # always return something or else the load balancer will mark it unhealthy and continue to reload the container
        failed, server_info = await self.mongo_server.get_mongo_info(False)
        output = server_info.copy()
        output["version"] = MCP_VERSION
        output["llm_provider"] = getattr(settings, "LLM_PROVIDER", "bedrock")
        output["llm_model_id"] = settings.LLM_MODEL_ID
        if not token:
            # no token, remove sensitive info
            output.pop("mongodb")
            output.pop("description")
            output["connected"] = server_info["mongodb"].get("connected", False)
            output["timestamp"] = server_info["mongodb"].get("timestamp", "")
        return output

    async def startup(self) -> None:
        try:
            await self.mongo_server.ensure_connection()
        except Exception as exc:
            logger.warning("Data-domain connection pre-warm failed: %s", exc)

    def _remote_call_fn(self, base_url: str, jwt: str, capture_doc_id: Optional[str] = None, local_token=None):
        """Build the sub-agent tool router: in-process when a local module serves the tool, else HTTP."""
        server = self.server

        async def mcp_call_fn(toolname: str, tool_input: dict) -> Any:
            if toolname in ("run_prompt", "agent_run_prompt"):
                return {"error": f"Agent tool recursion prevented: {toolname}"}
            if local_token is not None:
                handled, result = await server.call_prefixed(local_token, toolname, tool_input)
                if handled:
                    return result
            if "_" not in toolname:
                return {"error": f"Cannot resolve endpoint for unprefixed tool '{toolname}'"}
            endpoint_name, endpoint_tool_name = toolname.split("_", 1)
            headers = {"Authorization": f"Bearer {jwt}"}
            if capture_doc_id:
                headers[CAPTURE_HEADER] = capture_doc_id
                headers[CAPTURE_TOOL_HEADER] = toolname
            mcp_root = os.environ.get("MONGO_MCP_ROOT", "").rstrip("/")
            # A module another pod serves goes to its own base URL; everything else as before.
            remote_base = remote_modules.base_url_for(endpoint_name)
            if remote_base:
                url = f"{remote_base}/{endpoint_name}/mcp"
            else:
                url = f"{mcp_root}/{endpoint_name}/mcp" if mcp_root else f"{base_url}{endpoint_name}/mcp"
            cfg = {"url": url, "transport": "http", "headers": headers}
            client = fastmcp.Client({"mcpServers": {endpoint_name: cfg}}, timeout=60)
            last_exc = None
            for attempt in range(2):
                try:
                    async with client:
                        raw = await client.session.send_request(
                            mt.ClientRequest(mt.CallToolRequest(params=mt.CallToolRequestParams(
                                name=endpoint_tool_name, arguments=tool_input,
                            ))),
                            mt.CallToolResult,
                        )
                    if raw.content and hasattr(raw.content[0], "text"):
                        return raw.content[0].text
                    if raw.structuredContent is not None:
                        return json.dumps(raw.structuredContent)
                    return str(raw)
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0 and any(code in str(exc) for code in ("502", "503", "504")):
                        logger.warning("HTTP dispatch transient error for %s: %s", toolname, exc)
                        await asyncio.sleep(1)
                        continue
                    break
            logger.error("HTTP dispatch failed for %s: %s", toolname, last_exc)
            return {"error": f"Tool call failed: {last_exc}"}

        return mcp_call_fn

    def add_routes(self, app: FastAPI) -> None:
        server = self.server
        settings = server.settings
        middleware = self.middleware
        name = self.mount

        @app.get(f"/{name}/health")
        async def http_domain_health_check(
            token: Annotated[str | None, Depends(server.optional_token)]
        ) -> Dict[str, Any]:
            """Regular HTTP GET endpoint for health checks"""
            return await self.health(token)

        @app.get(f"/{name}/collection_info")
        async def http_get_collection_info(token: Annotated[str, Depends(server.require_token)]) -> Dict[str, Any]:
            """Regular HTTP GET endpoint for collection info"""
            results = await self.dispatch["get_collection_info"]()
            return {"collection_info": results}

        @app.get(f"/{name}/llm_tools")
        async def http_get_llm_tools(
            token: Annotated[str, Depends(server.require_token)], stage: str = "prod"
        ) -> Dict[str, Any]:
            """Returns preformatted Bedrock toolSpec JSON for the active tool endpoint (MongoDB annotations)."""
            stage = stage if stage in ("prod", "dev") else "prod"
            tools = middleware.build_tools_from_annotations(stage=stage)
            module_info = (middleware.ANNOTATIONS or {}).get("module_info", {})
            return {
                "tools": tools,
                "count": len(tools),
                "description": module_info.get("description", ""),
                "title": module_info.get("title", ""),
            }

        @app.get(f"/{name}/reset")
        async def reset_settings(token: Annotated[str, Depends(server.require_token)]) -> Dict[str, Any]:
            """Reload config from MongoDB and reconfigure the LLM client with the latest tool annotations."""
            logger.info(f"Begin settings reset for {name}")
            output = {"action": "reset settings"}
            try:
                self.load_config()
                new_client = ServerBedrockClient(settings)
                new_client.configure_tools(middleware.build_tools_from_annotations())
                server.llm_client = new_client
                output["result"] = "success"
                logger.info(f"Finished settings reset for {name}: Success")
            except Exception as e:
                logger.error(f"reset_settings failed: {e}")
                logger.debug("".join(traceback.format_exception(None, e, e.__traceback__)))
                output["error"] = f"Error executing reset_settings: {str(e)}"
                output["result"] = "failed"
                logger.info(f"Finished settings reset for {name}: Failed")
                return JSONResponse(output, 500)

            return output

        @app.post(f"/{name}/prompt/{{strategy_key}}")
        async def run_strategy(
            strategy_key: str, body: Dict[str, Any], request: Request,
            token: Annotated[str, Depends(server.require_token)],
        ) -> Dict[str, Any]:
            """Run the latest version of a strategy as a sub-agent that starts with the strategy in its prompt.

            Replies with the result when the run ends within 10 seconds, otherwise 202 while it
            continues in the background. Either way the run is saved to llm_history.
            """
            if "llm:invoke" not in token.get("scope", []):
                raise HTTPException(status_code=403, detail="Insufficient scope")

            session_id = _request_id(request)
            context = body.get("context")
            if not context:
                return JSONResponse({"error": "context must be a non-empty json object in the request body"}, 400)

            jwt = token.get("token")
            base_url = str(request.base_url)
            agent_id = token.get("agent_key", "unknown")

            # In-process when this host serves memory, otherwise from the host that does.
            reply = await self._remote_call_fn(base_url, jwt, local_token=token)(
                "memory_strategy_recall", {"name": strategy_key},
            )
            try:
                strategies = (json.loads(reply) if isinstance(reply, str) else reply)["strategies"]
            except (ValueError, KeyError, TypeError):
                logger.error("run_strategy: could not read strategy %r from memory: %.300s", strategy_key, reply)
                return JSONResponse({"error": f"Could not read strategy '{strategy_key}' from memory."}, 502)
            if not strategies:
                return JSONResponse({"error": f"Strategy '{strategy_key}' not found."}, 404)
            strategy = strategies[0]
            run = {
                "strategy_key": strategy_key,
                "strategy_version": strategy.get("version_seq"),
                "input_context": context,
            }

            async def _run_agent() -> dict:
                output = dict(run)

                # Pre-save: open the history record before the agent runs so we have an
                # _id to update when it finishes (or fails).
                doc_id: Optional[str] = None
                try:
                    doc_id = server.store.save_llm_conversation(
                        {**run, "status": "running", "session_id": session_id}, agent_id, name, strategy_key,
                    )
                except Exception as pre_save_err:
                    logger.warning("run_strategy failed to save initial snapshot: %s", pre_save_err)

                # Each receiving pod writes its own captured queries to llm_history, so this
                # only forwards the capture headers and lets the load balancer route freely.
                mcp_call_fn = self._remote_call_fn(
                    base_url, jwt,
                    capture_doc_id=doc_id if (_CAPTURE_LISTENER.enabled and doc_id) else None,
                    local_token=token,
                )

                try:
                    agent = PromptAgent(
                        settings=settings,
                        mcp_call_fn=mcp_call_fn,
                        tool_catalog=[*self.sub_agent_tools(), *await remote_modules.toolspecs(jwt)],
                    )
                    result = await agent.run(
                        prompt=f"Carry out the strategy '{strategy_key}' using the context given.",
                        context=context,
                        strategy=strategy,
                        session_id=session_id,
                        token=token,
                    )
                    output.update(result)
                except Exception as e:
                    logger.error("run_strategy agent failed for strategy %r: %s", strategy_key, e)
                    logger.debug("".join(traceback.format_exception(None, e, e.__traceback__)))
                    output["error"] = str(e)
                finally:
                    try:
                        output["status"] = "error" if output.get("error") else "complete"
                        server.store.save_llm_conversation(output, agent_id, name, strategy_key, doc_id=doc_id)
                    except Exception as save_err:
                        logger.warning("run_strategy failed to save agent snapshot: %s", save_err)
                return output

            # Launch the agent as an asyncio Task so it can outlive this request if needed.
            task = asyncio.create_task(_run_agent())
            try:
                # shield() keeps the agent running when the timeout fires; it still saves
                # its result to llm_history when it finishes.
                output = await asyncio.wait_for(asyncio.shield(task), timeout=10.0)
                status_code = 500 if output.get("error") else 200
                return JSONResponse(output, status_code)
            except asyncio.TimeoutError:
                return JSONResponse({
                    "status": "spawned",
                    "message": f"The sub-agent for strategy '{strategy_key}' is running in the background.",
                    "strategy_key": strategy_key,
                    "session_id": session_id,
                }, 202)
