"""Lane and coordinator tools.

task:coordinator records stay a plain memory document. task:lane records now hold
only the plan (spec, depends_on) in memory; runtime state (status, worker_id,
branch, attempt, events) lives in swarm_lane_state, a dedicated MongoDB collection
reached directly (decision 6b1c64f1d9cf8007d96d7473 supersedes the earlier
no-direct-DB-access rule for this addon). Memory writes still go through
server.call_prefixed with the caller's token.

Visibility and ownership:

- Memory records are written at scope 30 (this user, any agent), never shared,
  and the caller cannot choose the scope. owner is stamped from the verified
  token, never from an argument, and every read filters on it.
- lane_create is idempotent end to end: a retried call with the same spec
  returns the existing lane (in both swarm_lane_state and memory) unchanged;
  the same natural key with a different spec is a conflict, never a silent
  overwrite or a duplicate memory document.
- lane_update is now an atomic find_one_and_update on swarm_lane_state, not a
  memory read-merge-write: concurrent updates to different fields of the same
  lane no longer clobber each other. It is a plain write and checks no lease or
  attempt; ``claim`` is the tool that takes a lane.
"""

import datetime
from typing import Annotated, Any, Dict, List, Optional

from fastapi import Depends
from fastmcp.server.dependencies import AccessToken, get_access_token
from pydantic import Field

from . import lane_state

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


def _lane_view(doc: Dict[str, Any]) -> Dict[str, Any]:
    """A lane_state document without MongoDB's own _id, which callers never need."""
    return {key: value for key, value in doc.items() if key != "_id"}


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
        """Create a lane: its plan (spec, depends_on) in memory, its live state in swarm_lane_state.

        Idempotent: a retried call with the same (coordinator, lane_id, spec,
        depends_on) returns the existing lane and writes nothing new. The same
        (coordinator, lane_id) with a different spec is a conflict.
        """
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        coordinator, error = await _own_record(module, token, owner, coordinator_id, MEMORY_TYPE_COORDINATOR)
        if error:
            return error
        project = (coordinator.get("payload") or {}).get("project")
        depends_on = depends_on or []
        collection = module.lane_state_collection()

        existing = await lane_state.get_lane(collection, owner=owner, run=coordinator_id, lane=lane_id)
        if existing is not None:
            if existing.get("spec_hash") != lane_state.spec_hash(spec, depends_on):
                return {"error": "conflict: this lane already exists with a different spec"}
            return {"lane_state": _lane_view(existing), "created": False}

        memory_result = await _memory_call(
            module, token, "intake",
            content=f"Swarm lane {lane_id}: {spec}",
            memory_type=MEMORY_TYPE_LANE,
            session_id=coordinator.get("session_id"),
            payload={
                "owner": owner, "coordinator_memory_id": coordinator_id,
                "lane_id": lane_id, "project": project, "depends_on": depends_on, "spec": spec,
            },
            scope=RECORD_SCOPE, username=owner,
            tags=["swarm", "lane", lane_id],
            entities=[lane_id, *([project] if project else [])],
            related_docs=[{"id": coordinator_id, "relation": "lane_of", "explicit": True}],
        )
        memory_id = memory_result.get("id")
        if not memory_id:
            return {"error": "failed to write the lane plan to memory", "detail": memory_result}

        result = await lane_state.create_lane(
            collection, owner=owner, project=project, run=coordinator_id, lane=lane_id,
            memory_id=memory_id, spec=spec, depends_on=depends_on,
        )
        if result["error"]:
            return {"error": result["error"], "memory_id": memory_id}
        return {"lane_state": _lane_view(result["doc"]), "created": result["created"], "memory_id": memory_id}

    @module.tool()
    async def lane_get(
        coordinator_id: Annotated[str, Field(description="Coordinator record id the lane belongs to.")],
        lane_id: Annotated[str, Field(description="Lane identifier.")],
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Fetch one of the caller's lanes' live state (status, worker, branch, events)."""
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        doc = await lane_state.get_lane(module.lane_state_collection(), owner=owner, run=coordinator_id, lane=lane_id)
        if doc is None:
            return {"error": f"lane not found: {coordinator_id}/{lane_id}"}
        return {"lane_state": _lane_view(doc)}

    @module.tool()
    async def lane_list(
        coordinator_id: Annotated[str, Field(description="Coordinator record id to list lanes for.")],
        status: Annotated[Optional[str], Field(default=None, description="Filter to this status, e.g. 'ready', 'blocked', 'claimed', 'done', 'failed'.")] = None,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """List the caller's lanes' live state for one coordinator run, newest first."""
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        docs = await lane_state.list_lanes(module.lane_state_collection(), owner=owner, run=coordinator_id, status=status)
        return {"results": [_lane_view(doc) for doc in docs], "count": len(docs)}

    @module.tool()
    async def lane_update(
        coordinator_id: Annotated[str, Field(description="Coordinator record id the lane belongs to.")],
        lane_id: Annotated[str, Field(description="Lane identifier.")],
        status: Annotated[Optional[str], Field(default=None, description="New status, e.g. 'ready', 'blocked', 'claimed', 'done', 'failed'.")] = None,
        worker_id: Annotated[Optional[str], Field(default=None, description="Stable id of the worker now assigned to this lane.")] = None,
        branch: Annotated[Optional[str], Field(default=None, description="Git branch the worker is using for this lane.")] = None,
        event: Annotated[Optional[Dict[str, Any]], Field(default=None, description="An event to append to the lane's events[] log, e.g. {'type': 'claimed', 'by': 'worker-1'}. 'at' is stamped automatically if absent.")] = None,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Atomically update one of the caller's lanes: status/worker/branch and/or append an event.

        A plain write, not a claim: it checks no lease and no attempt number, so it can overwrite a
        claimed lane's status or worker. Use ``claim`` to take a lane; this is for the owner's own
        bookkeeping until heartbeat, complete and fail exist.
        """
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        doc = await lane_state.update_lane(
            module.lane_state_collection(), owner=owner, run=coordinator_id, lane=lane_id,
            status=status, worker_id=worker_id, branch=branch, event=event,
        )
        if doc is None:
            return {"error": f"lane not found: {coordinator_id}/{lane_id}"}
        return {"lane_state": _lane_view(doc)}

    @module.tool()
    async def claim(
        coordinator_id: Annotated[str, Field(description="Coordinator record id (the run) to claim a lane in.")],
        worker_id: Annotated[str, Field(description="Stable id of the claiming worker. Retrying with the same id returns its live claim.")],
        lane_id: Annotated[Optional[str], Field(default=None, description="Claim this lane. Omit to claim the oldest claimable lane in the run.")] = None,
        token: Annotated[AccessToken, Depends(get_access_token)] = None,
    ) -> Dict[str, Any]:
        """Claim a lane for a worker: atomic, first claim wins, with a 2 minute lease.

        A lane is claimable when it is ready, or its holder's lease has expired. When several
        workers race for a lane exactly one gets ``claimed`` true; the others get false and a
        reason. The result carries the lane's ``attempt`` number and, from memory, its plan
        (spec and depends_on). A worker that already holds a live claim gets it back unchanged.
        """
        owner = _owner(token)
        if not owner:
            return {"error": "No verified identity on this call."}
        result = await lane_state.claim_lane(
            module.lane_state_collection(), owner=owner, run=coordinator_id, worker_id=worker_id, lane=lane_id,
        )
        if not result["claimed"]:
            return {"claimed": False, "reason": result["reason"]}
        doc = result["doc"]
        response: Dict[str, Any] = {"claimed": True, "resumed": result["resumed"], "lane_state": _lane_view(doc)}
        plan_doc, plan_error = await _own_record(module, token, owner, doc["memory_id"], MEMORY_TYPE_LANE)
        if plan_error:
            response["plan_error"] = plan_error["error"]
        else:
            plan = plan_doc.get("payload") or {}
            response["plan"] = {"spec": plan.get("spec"), "depends_on": plan.get("depends_on", [])}
        return response
