"""Lane and coordinator tools: task:lane / task:coordinator records in the memory module.

These tools create, list and update plain memory documents by calling the
memory module's tools in-process, through ``server.call_prefixed``, with the
caller's own token.

Visibility and ownership:

- Records are written at scope 30 (this user, any agent), never shared. A
  caller cannot choose the scope. Scope 30 is also the only scope the memory
  ``query`` filter searches (scopes 0, 10 and 20 live in another collection),
  so lists and lookups by filter work.
- ``owner`` is stamped from the verified token, never from an argument, and
  every read filters on it. The memory module does not check ownership on
  writes by id, so ``lane_update`` checks it here.

``lane_update`` is a read-merge-write: it is not atomic and is not a claim.
Live lane state is meant to move to ``swarm_lane_state`` with an atomic claim;
this module only covers the plan records.
"""

import datetime
from typing import Annotated, Any, Dict, List, Optional

from fastapi import Depends
from fastmcp.server.dependencies import AccessToken, get_access_token
from pydantic import Field

MEMORY_TYPE_COORDINATOR = "task:coordinator"
MEMORY_TYPE_LANE = "task:lane"
RECORD_SCOPE = 30


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _owner(token) -> Optional[str]:
    """The verified identity the memory module scopes records by: the username claim, else the agent name."""
    claims = getattr(token, "claims", None)
    if claims is None and isinstance(token, dict):
        claims = token
    claims = claims or {}
    return claims.get("username") or claims.get("agent_name") or None


async def _memory_call(module, token, tool_name: str, **kwargs) -> Dict[str, Any]:
    """Call ``memory_<tool_name>`` in-process with the caller's token.

    Returns ``{"error": ...}`` instead of raising when the memory module is
    not enabled on this host.
    """
    handled, result = await module.server.call_prefixed(token, f"memory_{tool_name}", kwargs)
    if not handled:
        return {"error": f"memory module not enabled on this host; cannot call memory_{tool_name}"}
    return result


def _first_result(query_result: Any) -> Optional[Dict[str, Any]]:
    results = query_result.get("results") if isinstance(query_result, dict) else None
    return results[0] if results else None


async def _own_record(module, token, owner: str, memory_id: str, memory_type: str):
    """The record with this id if it exists, has this memory type and belongs to ``owner``; else an error dict."""
    doc = _first_result(await _memory_call(module, token, "query", ids=[memory_id]))
    if doc is None or doc.get("memory_type") != memory_type or (doc.get("payload") or {}).get("owner") != owner:
        return None, {"error": f"{memory_type} record not found: {memory_id}"}
    return doc, None


def register_lane_tools(module) -> None:
    """Register ``coordinator_*`` and ``lane_*`` tools on the given SwarmModule."""

    @module.tool()
    async def coordinator_create(
        project: Annotated[str, Field(description="Project or repo identifier this coordinator run plans for.")],
        driver: Annotated[Optional[str], Field(default=None, description="Free-text note on what started this run (idea, request, ticket).")] = None,
        session_id: Annotated[Optional[str], Field(default=None, description="Session id for this run; generated as '<owner>:<project>:<timestamp>' when omitted. Lanes inherit it.")] = None,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Create a task:coordinator memory record for one planning run, owned by the verified caller."""
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        payload = {"owner": owner, "project": project, "driver": driver, "created_at": _now()}
        return await _memory_call(
            module, token, "intake",
            content=f"Swarm coordinator run for project '{project}'." + (f" {driver}" if driver else ""),
            memory_type=MEMORY_TYPE_COORDINATOR,
            session_id=session_id or f"{owner}:{project}:{_now()}",
            payload=payload, scope=RECORD_SCOPE, username=owner,
            tags=["swarm", "coordinator", project], entities=[project],
        )

    @module.tool()
    async def coordinator_get(
        memory_id: Annotated[str, Field(description="ObjectId hex of the coordinator record.")],
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Fetch one of the caller's task:coordinator records by its memory id."""
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        doc, error = await _own_record(module, token, owner, memory_id, MEMORY_TYPE_COORDINATOR)
        return error or {"results": [doc], "count": 1}

    @module.tool()
    async def coordinator_list(
        project: Annotated[Optional[str], Field(default=None, description="Filter to coordinator runs for this project.")] = None,
        limit: Annotated[int, Field(default=20, description="Maximum records to return.", ge=1, le=200)] = 20,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """List the caller's task:coordinator records, newest first."""
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        filter_: Dict[str, Any] = {"memory_type": MEMORY_TYPE_COORDINATOR, "payload.owner": owner}
        if project:
            filter_["payload.project"] = project
        return await _memory_call(module, token, "query", filter=filter_, limit=limit)

    @module.tool()
    async def lane_create(
        coordinator_id: Annotated[str, Field(description="ObjectId hex of the caller's task:coordinator record this lane belongs to.")],
        lane_id: Annotated[str, Field(description="Short lane identifier unique within the coordinator run, e.g. 'A2'.")],
        spec: Annotated[str, Field(description="The work instruction for whichever worker claims this lane.")],
        depends_on: Annotated[Optional[List[str]], Field(default=None, description="lane_id values that must be done before this lane is ready.")] = None,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Create a task:lane record under the caller's coordinator. Status starts 'ready' with no dependencies, else 'blocked'.

        The lane takes its project and session from the coordinator and is owned by the verified caller.
        Not idempotent: a retry creates a second record until lanes get a natural key in swarm_lane_state.
        """
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        coordinator, error = await _own_record(module, token, owner, coordinator_id, MEMORY_TYPE_COORDINATOR)
        if error:
            return error
        project = (coordinator.get("payload") or {}).get("project")
        depends_on = depends_on or []
        payload = {
            "owner": owner,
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
            session_id=coordinator.get("session_id"),
            payload=payload, scope=RECORD_SCOPE, username=owner,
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
        """Fetch one of the caller's task:lane records, by memory id or by (coordinator_id, lane_id)."""
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        if memory_id:
            doc, error = await _own_record(module, token, owner, memory_id, MEMORY_TYPE_LANE)
            return error or {"results": [doc], "count": 1}
        if not (coordinator_id and lane_id):
            return {"error": "Provide memory_id, or both coordinator_id and lane_id."}
        filter_ = {
            "memory_type": MEMORY_TYPE_LANE,
            "payload.owner": owner,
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
        """List the caller's task:lane records for one coordinator run, newest first."""
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        filter_: Dict[str, Any] = {
            "memory_type": MEMORY_TYPE_LANE,
            "payload.owner": owner,
            "payload.coordinator_memory_id": coordinator_id,
        }
        if status:
            filter_["payload.status"] = status
        return await _memory_call(module, token, "query", filter=filter_, limit=limit)

    @module.tool()
    async def lane_update(
        memory_id: Annotated[str, Field(description="ObjectId hex of the caller's lane record to update.")],
        status: Annotated[Optional[str], Field(default=None, description="New status, e.g. 'ready', 'blocked', 'claimed', 'done', 'failed'.")] = None,
        worker_id: Annotated[Optional[str], Field(default=None, description="Stable id of the worker now assigned to this lane.")] = None,
        branch: Annotated[Optional[str], Field(default=None, description="Git branch the worker is using for this lane.")] = None,
        event: Annotated[Optional[Dict[str, Any]], Field(default=None, description="An event to append to the lane's events[] log, e.g. {'type': 'claimed', 'by': 'worker-1'}. 'at' is stamped automatically if absent.")] = None,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Update one of the caller's task:lane records: status/worker/branch and/or append an event.

        Reads the current payload, merges in the given fields, and writes the
        whole payload back: not atomic, and not a claim. Concurrent updates to
        the same lane can race.
        """
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        doc, error = await _own_record(module, token, owner, memory_id, MEMORY_TYPE_LANE)
        if error:
            return error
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
        # An update resets memory_type, importance and decay_rate unless they are passed again.
        return await _memory_call(
            module, token, "intake", _id=memory_id, payload=payload,
            memory_type=MEMORY_TYPE_LANE,
            importance=doc.get("importance", 0.5), decay_rate=doc.get("decay_rate", 0.01),
        )
