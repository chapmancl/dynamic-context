"""Lane and coordinator tools: task:lane / task:coordinator records in the memory module.

These tools create, list and update plain memory documents (no new MongoDB
collections) by calling the memory module's tools in-process, through
``server.call_prefixed``, with the caller's own token — the swarm addon
never opens its own connection to MongoDB.

Scope defaults to 0 (shared) for coordinator and lane records: swarm workers
run as separate automated agents and may not share the coordinator's own
token identity, so lanes must be visible to every worker, not just the one
that created them.

``lane_update`` is a plain read-merge-write: it is not atomic and is not a
claim. First-claim-wins coordination is ``swarm_claim``'s job (a later
addition), not this module.
"""

import datetime
from typing import Annotated, Any, Dict, List, Optional

from fastapi import Depends
from fastmcp.server.dependencies import AccessToken, get_access_token
from pydantic import Field

MEMORY_TYPE_COORDINATOR = "task:coordinator"
MEMORY_TYPE_LANE = "task:lane"


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


async def _memory_call(module, token, tool_name: str, **kwargs) -> Dict[str, Any]:
    """Call ``memory_<tool_name>`` in-process with the caller's token.

    Returns ``{"error": ...}`` instead of raising when the memory module is
    not enabled on this host — swarm declares ``requires=("memory",)`` so
    that should not happen, but a bad deployment should fail with a clear
    message rather than an unhandled exception.
    """
    handled, result = await module.server.call_prefixed(token, f"memory_{tool_name}", kwargs)
    if not handled:
        return {"error": f"memory module not enabled on this host; cannot call memory_{tool_name}"}
    return result


def _first_result(query_result: Any) -> Optional[Dict[str, Any]]:
    results = query_result.get("results") if isinstance(query_result, dict) else None
    return results[0] if results else None


def register_lane_tools(module) -> None:
    """Register ``coordinator_*`` and ``lane_*`` tools on the given SwarmModule."""

    @module.tool()
    async def coordinator_create(
        project: Annotated[str, Field(description="Project or repo identifier this coordinator run plans for.")],
        driver: Annotated[Optional[str], Field(default=None, description="Free-text note on what started this run (idea, request, ticket).")] = None,
        session_id: Annotated[Optional[str], Field(default=None, description="Session id for this planning run; recommended '<username>:<project>:<timestamp>'.")] = None,
        scope: Annotated[int, Field(default=0, description="Memory visibility scope. 0=shared (default): visible to every swarm worker regardless of its own agent identity.")] = 0,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Create a task:coordinator memory record for one planning run. Lanes reference it by coordinator_memory_id."""
        payload = {"project": project, "driver": driver, "status": "running", "created_at": _now()}
        return await _memory_call(
            module, token, "intake",
            content=f"Swarm coordinator run for project '{project}'." + (f" {driver}" if driver else ""),
            memory_type=MEMORY_TYPE_COORDINATOR,
            session_id=session_id, payload=payload, scope=scope,
            tags=["swarm", "coordinator", project], entities=[project],
        )

    @module.tool()
    async def coordinator_get(
        memory_id: Annotated[str, Field(description="ObjectId hex of the coordinator record.")],
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Fetch a task:coordinator record by its memory id."""
        return await _memory_call(module, token, "query", ids=[memory_id])

    @module.tool()
    async def coordinator_list(
        project: Annotated[Optional[str], Field(default=None, description="Filter to coordinator runs for this project.")] = None,
        status: Annotated[Optional[str], Field(default=None, description="Filter to this status, e.g. 'running' or 'done'.")] = None,
        limit: Annotated[int, Field(default=20, description="Maximum records to return.", ge=1, le=200)] = 20,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """List task:coordinator records, newest first."""
        filter_: Dict[str, Any] = {"memory_type": MEMORY_TYPE_COORDINATOR}
        if project:
            filter_["payload.project"] = project
        if status:
            filter_["payload.status"] = status
        return await _memory_call(module, token, "query", filter=filter_, limit=limit)

    @module.tool()
    async def lane_create(
        coordinator_id: Annotated[str, Field(description="ObjectId hex of the task:coordinator record this lane belongs to.")],
        lane_id: Annotated[str, Field(description="Short lane identifier unique within the coordinator run, e.g. 'A2'.")],
        spec: Annotated[str, Field(description="The work instruction for whichever worker claims this lane.")],
        depends_on: Annotated[Optional[List[str]], Field(default=None, description="lane_id values that must be status 'done' before this lane is ready.")] = None,
        project: Annotated[Optional[str], Field(default=None, description="Project or repo identifier, so lane_list can filter without a coordinator id.")] = None,
        session_id: Annotated[Optional[str], Field(default=None, description="Session id; defaults to the coordinator's own session.")] = None,
        scope: Annotated[int, Field(default=0, description="Memory visibility scope. 0=shared (default), so any swarm worker can find and claim it.")] = 0,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Create a task:lane memory record. Status starts 'ready' with no dependencies, else 'blocked'."""
        depends_on = depends_on or []
        payload = {
            "coordinator_memory_id": coordinator_id,
            "lane_id": lane_id,
            "project": project,
            "depends_on": depends_on,
            "spec": spec,
            "status": "blocked" if depends_on else "ready",
            "worker_id": None,
            "branch": None,
            "events": [{"type": "created", "at": _now()}],
        }
        return await _memory_call(
            module, token, "intake",
            content=f"Swarm lane {lane_id}: {spec}",
            memory_type=MEMORY_TYPE_LANE,
            session_id=session_id, payload=payload, scope=scope,
            tags=["swarm", "lane", lane_id],
            entities=[lane_id, *([project] if project else [])],
            related_docs=[{"id": coordinator_id, "relation": "lane_of", "explicit": True}],
        )

    @module.tool()
    async def lane_get(
        memory_id: Annotated[Optional[str], Field(default=None, description="ObjectId hex of the lane record. Preferred when known.")] = None,
        coordinator_id: Annotated[Optional[str], Field(default=None, description="Coordinator record id; combine with lane_id when memory_id is not known.")] = None,
        lane_id: Annotated[Optional[str], Field(default=None, description="Lane identifier; combine with coordinator_id when memory_id is not known.")] = None,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Fetch one task:lane record, by memory id or by (coordinator_id, lane_id)."""
        if memory_id:
            return await _memory_call(module, token, "query", ids=[memory_id])
        if not (coordinator_id and lane_id):
            return {"error": "Provide memory_id, or both coordinator_id and lane_id."}
        filter_ = {
            "memory_type": MEMORY_TYPE_LANE,
            "payload.coordinator_memory_id": coordinator_id,
            "payload.lane_id": lane_id,
        }
        return await _memory_call(module, token, "query", filter=filter_, limit=1)

    @module.tool()
    async def lane_list(
        coordinator_id: Annotated[str, Field(description="Coordinator record id to list lanes for.")],
        status: Annotated[Optional[str], Field(default=None, description="Filter to this status, e.g. 'ready', 'blocked', 'claimed', 'done', 'failed'.")] = None,
        limit: Annotated[int, Field(default=50, description="Maximum lanes to return.", ge=1, le=500)] = 50,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """List task:lane records for one coordinator run, newest first."""
        filter_: Dict[str, Any] = {"memory_type": MEMORY_TYPE_LANE, "payload.coordinator_memory_id": coordinator_id}
        if status:
            filter_["payload.status"] = status
        return await _memory_call(module, token, "query", filter=filter_, limit=limit)

    @module.tool()
    async def lane_update(
        memory_id: Annotated[str, Field(description="ObjectId hex of the lane record to update.")],
        status: Annotated[Optional[str], Field(default=None, description="New status, e.g. 'ready', 'blocked', 'claimed', 'done', 'failed'.")] = None,
        worker_id: Annotated[Optional[str], Field(default=None, description="Stable id of the worker now assigned to this lane.")] = None,
        branch: Annotated[Optional[str], Field(default=None, description="Git branch the worker is using for this lane.")] = None,
        event: Annotated[Optional[Dict[str, Any]], Field(default=None, description="An event to append to the lane's events[] log, e.g. {'type': 'claimed', 'by': 'worker-1'}. 'at' is stamped automatically if absent.")] = None,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Update a task:lane record's status/worker/branch and/or append an event.

        Reads the current payload, merges in the given fields, and writes the
        whole payload back — not atomic, and not a claim. Concurrent updates
        to the same lane can race; first-claim-wins coordination belongs to
        swarm_claim, not this tool.
        """
        existing = await _memory_call(module, token, "query", ids=[memory_id])
        doc = _first_result(existing)
        if doc is None:
            return {"error": f"Lane record not found: {memory_id}"}
        payload = dict(doc.get("payload") or {})
        if status is not None:
            payload["status"] = status
        if worker_id is not None:
            payload["worker_id"] = worker_id
        if branch is not None:
            payload["branch"] = branch
        if event is not None:
            stamped = dict(event)
            stamped.setdefault("at", _now())
            payload["events"] = [*payload.get("events", []), stamped]
        return await _memory_call(module, token, "intake", _id=memory_id, payload=payload)
