"""Query capture: logs the MongoDB commands a tool call ran onto its llm_history record."""

import asyncio
import datetime
import logging

from bson import ObjectId
from starlette.types import ASGIApp, Receive, Scope, Send

from ..mongodb_client import _CAPTURE_LISTENER, _query_capture_registry, query_capture_cv

logger = logging.getLogger(__name__)

CAPTURE_HEADER = "x-capture-doc-id"
CAPTURE_TOOL_HEADER = "x-capture-tool"


async def _push_query_log(mongo_client, doc_id: str, tool_name: str, captured: list) -> None:
    entries = []
    for query in captured:
        entry = {
            "tool": tool_name,
            "command": query.get("command"),
            "database": query.get("database"),
            "collection": query.get("collection"),
            "ts": datetime.datetime.now().isoformat(),
        }
        if "pipeline" in query:
            entry["pipeline"] = query["pipeline"]
        else:
            for field in ("filter", "projection", "sort", "limit"):
                if field in query:
                    entry[field] = query[field]
        entries.append(entry)
    try:
        await mongo_client.ensure_connection()
        result = mongo_client.db["llm_history"].update_one(
            {"_id": ObjectId(doc_id)},
            {"$push": {"queries_used": {"$each": entries}}},
        )
        if asyncio.iscoroutine(result) or asyncio.isfuture(result):
            await result
    except Exception as exc:
        logger.warning("query_log push failed (doc_id=%s tool=%s): %s", doc_id, tool_name, exc)


class QueryCaptureMiddleware:
    """ASGI middleware: captures queries for requests that carry the capture header."""

    def __init__(self, app: ASGIApp, mongo_client) -> None:
        self.app = app
        self.mongo_client = mongo_client

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and _CAPTURE_LISTENER.enabled:
            headers = dict(scope.get("headers", []))
            doc_id = headers.get(CAPTURE_HEADER.encode(), b"").decode()
            if doc_id:
                tool_name = headers.get(CAPTURE_TOOL_HEADER.encode(), b"").decode() or "unknown"
                request_key = f"{doc_id}:{id(scope)}"
                _query_capture_registry[request_key] = []
                context_token = query_capture_cv.set(request_key)
                try:
                    await self.app(scope, receive, send)
                finally:
                    query_capture_cv.reset(context_token)
                    captured = _query_capture_registry.pop(request_key, [])
                    if captured:
                        asyncio.create_task(_push_query_log(self.mongo_client, doc_id, tool_name, captured))
                return
        await self.app(scope, receive, send)
