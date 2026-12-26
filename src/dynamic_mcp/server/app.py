"""The dynamic-mcp host: a FastAPI app that mounts the MCP server of each enabled tool module."""

import asyncio
import datetime
import json
import logging
import os
import traceback
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Annotated, Any, Dict, Iterable, List, Optional, Tuple

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.responses import JSONResponse

from .. import __version__ as MCP_VERSION
from .. import remote_modules
from ..addon import resolve_module_class, validate_addon
from ..bedrock_client import ServerBedrockClient
from ..config_store import ConfigStore
from ..mongo_token_verifier import MongoTokenVerifier
from ..identity import IMPERSONATE_SCOPE, username_for
from ..mongodb_client import set_query_capture_enabled
from ..remote_auth import RemoteIdentityStore
from .base import ToolModule
from .capture import QueryCaptureMiddleware

logger = logging.getLogger(__name__)

DEFAULT_MODULES = "query,memory,agent"
BUILTIN_MODULES = ("query", "memory", "agent")

_bearer = HTTPBearer()
_optional_bearer = HTTPBearer(auto_error=False)


def _is_disconnect_exc(exc) -> bool:
    import anyio
    from starlette.requests import ClientDisconnect
    if isinstance(exc, (ClientDisconnect, anyio.ClosedResourceError, anyio.BrokenResourceError)):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return all(_is_disconnect_exc(e) for e in exc.exceptions)
    return False


class _ClientDisconnectFilter(logging.Filter):
    """Collapse MCP SDK tracebacks caused by clients disconnecting mid-request into one warning."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        msg = record.getMessage()
        if exc is not None and _is_disconnect_exc(exc):
            if record.name == "mcp.server.streamable_http":
                record.msg, record.args, record.exc_info, record.exc_text = (
                    "MCP client disconnected before request completed", None, None, None)
                record.levelno, record.levelname = logging.WARNING, "WARNING"
                return True
            return False
        # lowlevel server logs the ClientDisconnect without exc_info; its str() is empty
        if record.name == "mcp.server.lowlevel.server" and msg.strip() == "Received exception from stream:":
            return False
        return True


def configure_logging() -> None:
    """Apply LOG_LEVEL (default WARNING) and keep the HTTP and MCP libraries quiet."""
    level_name = os.getenv("LOG_LEVEL", "WARNING").strip().upper()
    valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    log_level = getattr(logging, level_name) if level_name in valid_levels else logging.WARNING
    logging.basicConfig(level=log_level)
    logging.getLogger().setLevel(log_level)
    logging.getLogger("dynamic_mcp").setLevel(log_level)
    for name in (
        "uvicorn.access", "uvicorn.error", "fastapi", "uvicorn",
        "fastmcp.server.mixins.mcp_operations", "mcp.server.lowlevel.server",
        "mcp.server.streamable_http", "mcp.server.streamable_http_manager",
        "mcp.client.streamable_http", "httpx", "urllib3",
    ):
        logging.getLogger(name).setLevel(max(logging.WARNING, log_level))
    disconnect_filter = _ClientDisconnectFilter()
    for name in ("mcp.server.streamable_http", "mcp.server.streamable_http_manager", "mcp.server.lowlevel.server"):
        logging.getLogger(name).addFilter(disconnect_filter)
    if level_name not in valid_levels:
        logger.warning("Invalid LOG_LEVEL %r; using WARNING", level_name)


def _auth_cache_seconds() -> int:
    raw = os.environ.get("MCP_AUTH_CACHE_SECONDS", "").strip()
    if not raw:
        return 60
    try:
        seconds = int(raw)
    except ValueError:
        seconds = -1
    if seconds < 0:
        raise ValueError("MCP_AUTH_CACHE_SECONDS must be a whole number of seconds, 0 or more")
    return seconds


async def _add_request_id(request: Request, call_next):
    raw_headers = dict(request.scope.get("headers", []))
    existing_id = raw_headers.get(b"x-request-id", b"").decode()
    request.state.request_id = existing_id or str(uuid.uuid4())
    response = await call_next(request)
    response.headers["x-request-id"] = request.state.request_id
    return response


class DynamicMCPServer:
    """Builds the host from tool modules.

    MCP_MODULES (default "query,memory,agent") names the modules to mount: built-ins, or
    modules another installed package registers in the "dynamic_mcp.modules" entry-point
    group. ``add_module()`` enables a module supplied in code. Nothing else is loaded.

    With MCP_AUTH_URL set the host is addon-only and detached: it checks tokens through
    another host's /auth/verify and has no MongoDB client, stored instructions or model client.
    """

    def __init__(self, settings, modules: Optional[Iterable[str]] = None):
        configure_logging()
        self.settings = settings
        names = modules if modules is not None else (os.getenv("MCP_MODULES") or DEFAULT_MODULES).split(",")
        self._enabled = [name.strip() for name in names if name.strip()]
        self._added: List[ToolModule] = []
        self.extra_handlers: list = []
        self.extra_steps: list = []
        self._registry = None
        self.modules: Dict[str, ToolModule] = {}
        self._by_mount: Dict[str, ToolModule] = {}

        auth_url = os.environ.get("MCP_AUTH_URL", "").strip()
        self.detached = bool(auth_url)
        if self.detached and any(name in BUILTIN_MODULES for name in self._enabled):
            raise ValueError("MCP_AUTH_URL is for addon-only hosts; query, memory and agent need MongoDB.")
        # MCP_AUTH_ENABLED=false is only for hosts behind a gateway that already validated the token.
        strict = os.environ.get("MCP_AUTH_ENABLED", "true").lower() in ("1", "true", "yes")
        if self.detached:
            self.store = None
            self.llm_client = None
            self.auth = MongoTokenVerifier(RemoteIdentityStore(auth_url, _auth_cache_seconds()), strict=strict)
        else:
            self.store = ConfigStore(settings)
            self.auth = MongoTokenVerifier(self.store, strict=strict)
        if not strict:
            logger.info("FastMCP auth in non-strict mode (MCP_AUTH_ENABLED=false) — identity parsed from token, validation skipped")
        if not self.detached:
            if not getattr(settings, "agent_instructions", ""):
                settings.agent_instructions = self._stored_instructions()
            self.llm_client = ServerBedrockClient(settings)
            set_query_capture_enabled(os.environ.get("QUERY_LOGGING", "").lower() in ("1", "true", "yes"))

    # ---- modules ----

    def _stored_instructions(self) -> str:
        """The system prompt from the master_instructions strategy in memory, or ""."""
        try:
            text = self.store.master_instructions(self.settings.memory_db)
        except Exception as e:
            logger.warning("Could not read master_instructions from memory: %s", e)
            return ""
        return text if isinstance(text, str) else ""

    def add_module(self, module: ToolModule) -> None:
        """Enable a module supplied in code, in addition to those named in MCP_MODULES."""
        self._added.append(module)

    def add_handler(self, handler) -> None:
        """Add a QueryHandler that data-domain tool configs can select. Call before build_app().

        Used only when the query module is enabled.
        """
        self.extra_handlers.append(handler)

    def add_step(self, step) -> None:
        """Add a QueryStep that multi-step functions can use. Call before build_app()."""
        self.extra_steps.append(step)

    def handler_registry(self):
        """The handlers and steps a tool config may name: the built-ins plus those added in code."""
        if self._registry is None:
            # Imported here so a memory-only host never loads the query tools.
            from ..tools import builtin_registry

            registry = builtin_registry()
            for handler in self.extra_handlers:
                registry.add_handler(handler)
            for step in self.extra_steps:
                registry.add_step(step)
            self._registry = registry
        return self._registry

    def _resolve(self, name: str) -> ToolModule:
        return resolve_module_class(name)()

    def _load_modules(self) -> None:
        named = [(name, self._resolve(name)) for name in self._enabled]
        for name, module in named:
            validate_addon(type(module), name)
        for module in self._added:
            validate_addon(type(module))
        for module in [*(module for _, module in named), *self._added]:
            if module.name in self.modules:
                raise ValueError(f"MCP module '{module.name}' is enabled more than once.")
            self.modules[module.name] = module
        for module in self.modules.values():
            missing = [name for name in module.requires if name not in self.modules]
            if missing:
                raise ValueError(f"MCP module '{module.name}' also needs {missing}; add them to MCP_MODULES.")
        remote = remote_modules.parse(os.environ.get("MCP_REMOTE_MODULES", ""), os.environ.get("MONGO_MCP_ROOT", ""))
        for name in remote:
            if name in self.modules:
                raise ValueError(f"MCP_REMOTE_MODULES names '{name}', which this host also serves.")
        for module in self.modules.values():
            module.setup(self)
            if module.mount in self._by_mount:
                raise ValueError(f"Two MCP modules are mounted at '/{module.mount}'.")
            self._by_mount[module.mount] = module
            if module.mount in remote:
                raise ValueError(f"MCP_REMOTE_MODULES names '{module.mount}', which this host also serves.")

    # ---- in-process tool calls and catalogs ----

    def tool_catalog(self) -> List[Dict[str, Any]]:
        """Bedrock toolSpecs of every enabled module, named '<mount>_<tool>' (the sub-agent catalog)."""
        return [spec for module in self.modules.values() for spec in module.catalog()]

    async def call_prefixed(self, token, toolname: str, tool_input: dict) -> Tuple[bool, Any]:
        """Run '<mount>_<tool>' in-process when a module here serves it; else report it unhandled."""
        if not toolname or "_" not in toolname:
            return (False, None)
        mount, bare_name = toolname.split("_", 1)
        module = self._by_mount.get(mount)
        if module is None or bare_name not in module.dispatch:
            return (False, None)
        return (True, await module.call(token, bare_name, tool_input))

    # ---- auth dependencies for HTTP routes ----

    def _verify(self, credentials: HTTPAuthorizationCredentials) -> Any:
        allowed, agent_rec = self.auth.identity_store.check_authorization(credentials.credentials)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authentication credentials",
                headers={"WWW-Authenticate": "Bearer"},
            )
        agent_rec["token"] = credentials.credentials
        return agent_rec

    async def require_token(self, credentials: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)]) -> Any:
        """FastAPI dependency: the caller's verified agent record, or 401."""
        return self._verify(credentials)

    async def optional_token(
        self, credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(_optional_bearer)]
    ) -> Any:
        """FastAPI dependency: the verified agent record, or None when no token was sent."""
        return self._verify(credentials) if credentials else None

    # ---- app ----

    @asynccontextmanager
    async def _lifespan(self, app):
        async with AsyncExitStack() as stack:
            for module in self.modules.values():
                await stack.enter_async_context(module.http_app.lifespan(app))
            for module in self.modules.values():
                await module.startup()
            yield

    def build_app(self) -> FastAPI:
        """Load the enabled modules and return the FastAPI app. Call it once."""
        self._load_modules()
        app = FastAPI(title=self.settings.TOOL_NAME or "dynamic-mcp", lifespan=self._lifespan)
        if not self.detached:
            app.add_middleware(QueryCaptureMiddleware, mongo_client=self.store.mongo_client)
        app.middleware("http")(_add_request_id)
        self._add_core_routes(app)
        for module in self.modules.values():
            module.add_routes(app)
        # Mounted last so an MCP app never shadows the HTTP routes under the same prefix.
        for module in self.modules.values():
            app.mount(f"/{module.mount}", module.http_app)
        return app

    def _active_endpoints(self, refresh: bool = False) -> List[str]:
        names: List[str] = []
        for module in self.modules.values():
            names.extend(name for name in module.endpoints(refresh) if name not in names)
        return names

    def _ping_config_db(self) -> None:
        client = self.store.mongo_client
        client.sync_connect_to_mongodb()
        client.client.admin.command("ping")

    async def health(self, token) -> Dict[str, Any]:
        for module in self.modules.values():
            report = await module.health(token)
            if report is not None:
                return report
        if self.detached:
            return {"status": "healthy", "version": MCP_VERSION}
        # No enabled module reports health (no data domain): check the shared config database.
        try:
            await asyncio.to_thread(self._ping_config_db)
            connected = True
        except Exception as exc:
            logger.error("Health check failed: %s", exc)
            connected = False
        return {
            "status": "healthy" if connected else "unhealthy",
            "connected": connected,
            "version": MCP_VERSION,
            "llm_provider": getattr(self.settings, "LLM_PROVIDER", "bedrock"),
            "llm_model_id": self.settings.LLM_MODEL_ID,
        }

    def _add_core_routes(self, app: FastAPI) -> None:
        settings = self.settings
        store = self.store

        @app.get("/")
        async def root_endpoint(token: Annotated[str | None, Depends(self.optional_token)]) -> Dict[str, Any]:
            """Root endpoint"""
            if not token:
                return {"message": "OK", "status": "running"}
            return {
                "message": "MongoDB Vector Server MCP",
                "status": "running",
                "version": MCP_VERSION,
                "available_tools": self._active_endpoints(),
                "available_endpoints": [
                    *(line for module in self.modules.values() for line in module.route_docs),
                    "GET  /tools_config",
                    "POST /vectorize",
                ],
            }

        # this is for the AWS load balancer health check
        @app.get("/health")
        async def http_health_check(token: Annotated[str | None, Depends(self.optional_token)]) -> Dict[str, Any]:
            """Regular HTTP GET endpoint for health checks"""
            return await self.health(token)

        @app.get("/tools_config")
        async def http_get_tools_config(token: Annotated[str, Depends(self.require_token)]) -> Dict[str, Any]:
            """Regular HTTP GET endpoint for tools config"""
            return {"available_tools": self._active_endpoints(refresh=True), "tool_name": settings.TOOL_NAME}

        if self.detached:
            return

        @app.post("/auth/verify")
        async def verify_token(token: Annotated[Optional[Any], Depends(self.optional_token)]) -> Dict[str, Any]:
            """Check the bearer token for hosts that run without a database; answers with the caller's identity."""
            if not token:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid authentication credentials",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return {
                "agent_key": token["agent_key"],
                "agent_name": token["agent_name"],
                "scope": token.get("scope", ["read"]),
                "aliases": list(token.get("aliases") or []),
            }

        @app.post("/vectorize")
        async def vectorize_text(
            body: Dict[str, Any], token: Annotated[str, Depends(self.require_token)]
        ) -> Dict[str, Any]:
            """
            API endpoint to vectorize input text using the LLM embedding model.
            this is not an MCP tool
            """
            try:
                if "llm:invoke" not in token.get("scope", []):
                    raise HTTPException(status_code=403, detail="Insufficient scope")

                text_chunk = body.get("textChunk")
                if not text_chunk or not isinstance(text_chunk, str):
                    raise Exception("textChunk must be a non-empty string in the request body")

                vector_info = await self.llm_client.generate_embedding(text_chunk)
                logger.info(f"Vectorization successful for input text of length {len(text_chunk)}")
                return {
                    "input_text": text_chunk,
                    "embedding_model": vector_info["embedding_model"],
                    "vector": vector_info["vector"],
                }

            except HTTPException as he:
                logger.error(f"Authorization failed: {he.detail}")
                return JSONResponse(status_code=he.status_code, content={"error": he.detail})
            except Exception as e:
                logger.error(f"Vectorization failed: {e}")
                logger.debug("".join(traceback.format_exception(None, e, e.__traceback__)))
                return {
                    "error": f"Error executing vectorize_text: {str(e)}",
                    "body": json.dumps(body),
                }

        @app.post("/llm_history/save")
        async def save_llm_history(
            body: Dict[str, Any], token: Annotated[str, Depends(self.require_token)]
        ) -> Dict[str, Any]:
            """
            Save LLM conversation history to MongoDB llm_history collection.

            Body parameters:
                username (str): Username of the user
                prompt (str): The prompt/question sent to the LLM
                response (str): The LLM's response
                tool_name (str, optional): Name of the tool/service (default: settings.TOOL_NAME)
                prompt_name (str, optional): Name of the specific prompt (default: "user_query")
                metadata (dict, optional): Additional metadata to store

            Returns:
                dict: {"status": "success", "id": "<document_id>"} or {"status": "error", "error": "<message>"}
            """
            try:
                username = body.get("username")
                prompt = body.get("prompt")
                response = body.get("response")

                for field, value in (("username", username), ("prompt", prompt), ("response", response)):
                    if not value:
                        return JSONResponse(
                            status_code=400,
                            content={"status": "error", "error": f"{field} is required"},
                        )

                # The username must be the caller's own name, or any name when the caller
                # holds verified_impersonate (the webui). The rule lives in identity.username_for.
                try:
                    username = username_for(
                        username,
                        canonical=token.get("agent_name", ""),
                        aliases=token.get("aliases") or [],
                        impersonate=IMPERSONATE_SCOPE in (token.get("scope") or []),
                    )
                except PermissionError as error:
                    return JSONResponse(status_code=403, content={"status": "error", "error": str(error)})

                tool_name = body.get("tool_name", settings.TOOL_NAME)
                prompt_name = body.get("prompt_name", "user_query")
                conversation_data = {
                    "username": username,
                    "prompt": prompt,
                    "response": response,
                    "metadata": body.get("metadata", {}),
                }

                # Use agent_id from token if available, otherwise use username
                doc_id = store.save_llm_conversation(
                    conversation_data=conversation_data,
                    agent_id=token.get("agent_name", username),
                    tool_name=tool_name,
                    prompt_name=prompt_name,
                )

                if doc_id:
                    logger.info(f"LLM history saved for user: {username}, id: {doc_id}")
                    return {
                        "status": "success",
                        "id": doc_id,
                        "username": username,
                        "tool_name": tool_name,
                        "prompt_name": prompt_name,
                    }
                logger.error("Failed to save LLM history to MongoDB")
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "error": "Failed to save to database"},
                )

            except Exception as e:
                logger.error(f"Error saving LLM history: {e}")
                logger.debug("".join(traceback.format_exception(None, e, e.__traceback__)))
                return JSONResponse(
                    status_code=500,
                    content={"status": "error", "error": str(e)},
                )

        @app.post("/metrics")
        async def record_metrics(
            body: Dict[str, Any], token: Annotated[str, Depends(self.require_token)]
        ) -> Dict[str, Any]:
            """Upsert per-user and per-session token usage."""
            try:
                browser_id = str(body.get("browserId", "") or "")
                username = str(body.get("username", "") or "")
                ip = str(body.get("ip", "") or "")
                session_id = str(body.get("sessionId", "") or "")
                input_tokens = int(body.get("inputTokens", 0) or 0)
                output_tokens = int(body.get("outputTokens", 0) or 0)
                data_domains = body.get("dataDomains") or []
                if isinstance(data_domains, str):
                    data_domains = [data_domains]
                data_domains = [str(domain) for domain in data_domains if str(domain).strip()]

                now = datetime.datetime.now(datetime.timezone.utc)
                await store.mongo_client.ensure_connection()

                async def resolve(result):
                    if asyncio.iscoroutine(result) or asyncio.isfuture(result):
                        return await result
                    return result

                collection = store.mongo_client.db["user_metrics"]
                await resolve(collection.update_one(
                    {"browserId": browser_id, "username": username, "ip": ip},
                    {
                        "$inc": {"turns": 1, "inputTokens": input_tokens, "outputTokens": output_tokens},
                        "$addToSet": {"sessionIds": session_id},
                        "$setOnInsert": {"firstSeen": now},
                        "$set": {"lastSeen": now},
                    },
                    upsert=True,
                ))

                if session_id:
                    session_update = {
                        "$inc": {"turns": 1, "inputTokens": input_tokens, "outputTokens": output_tokens},
                        "$setOnInsert": {
                            "browserId": browser_id,
                            "username": username,
                            "ip": ip,
                            "startedAt": now,
                        },
                        "$set": {"lastActivityAt": now},
                    }
                    if data_domains:
                        session_update["$push"] = {"domainUsage": {
                            "ts": now,
                            "dataDomains": data_domains,
                            "inputTokens": input_tokens,
                            "outputTokens": output_tokens,
                            "totalTokens": input_tokens + output_tokens,
                        }}
                    await resolve(store.mongo_client.db["tracking_sessions"].update_one(
                        {"sessionId": session_id}, session_update, upsert=True,
                    ))
                else:
                    logger.warning("[METRICS] no sessionId in body — skipping tracking_sessions rollup")
                return {"status": "ok"}
            except Exception as exc:
                logger.warning("[METRICS] FAILED: %s", exc)
                logger.warning("[METRICS] %s", "".join(traceback.format_exception(None, exc, exc.__traceback__)))
                return JSONResponse(status_code=500, content={"error": str(exc)})
