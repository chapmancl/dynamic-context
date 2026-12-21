"""Runtime lane state: swarm_lane_state, a dedicated MongoDB collection for one lane's
live status, owner, worker and events — separate from the task:lane plan document in
memory, which keeps only the spec and depends_on (decision 6b1c64f1d9cf8007d96d7473).

Natural key: (owner, project, run, lane), unique. ``run`` is the owning coordinator's
memory id. Creating a lane is an upsert on that key with $setOnInsert, so a retried
create returns the existing lane unchanged; the same key with a different spec is a
conflict, never a silent overwrite (the addendum to 6b1c64f1d9cf8007d96d7473).

This is a minimal atomic store: natural-key dedup, a single-document conditional
update, and the claim (a conditional findAndModify that takes a ready lane, or one whose
lease has expired, and bumps its attempt number). Heartbeat, complete and fail require
the active worker, attempt number, and lease.
"""

import datetime
import hashlib
import json
from typing import Any, Dict, List, Optional

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

COLLECTION = "swarm_lane_state"
NATURAL_KEY = ("owner", "project", "run", "lane")
LEASE_SECONDS = 120  # decision 6b1c64f1d9cf8007d96d7473: lease 2 minutes, heartbeat 30 seconds
BLOCKED_DEPENDS = "blocked_depends"  # waiting on dependencies that are not done yet
DEFAULT_MAX_RETRIES = 1  # a failed attempt is always retried once, by any worker, before the lane is failed
DEFAULT_MAX_ATTEMPTS = 3  # claims a lane gets (since its last manual retry) before an expired lease fails it
FAILED_MAX_RETRY = "failed_max_retry"  # lease expired with no attempts left; terminal like "failed"
FAILED_STATUSES = ("failed", FAILED_MAX_RETRY)


def spec_hash(spec: str, depends_on: List[str]) -> str:
    """A stable hash of a lane's plan, to detect the same natural key reused for different work."""
    blob = json.dumps({"spec": spec, "depends_on": sorted(depends_on)}, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


async def ensure_indexes(collection) -> None:
    """Call once at startup. create_index is idempotent — safe to call on every boot."""
    await collection.create_index(
        [(field, 1) for field in NATURAL_KEY], unique=True, name="swarm_lane_state_natural_key",
    )
    # One query finds every lane still waiting on a finishing lane.
    await collection.create_index(
        [("owner", 1), ("run", 1), ("pending_deps", 1)], name="swarm_lane_state_pending_deps",
    )


async def reconcile_lane(
    collection, *, owner: str, run: str, lane: str, depends_on: List[str],
) -> Optional[Dict[str, Any]]:
    """Catch a newly inserted blocked lane up with dependencies that finished before it existed.

    A dependency that finished before this lane was inserted never saw it in
    ``release_dependents``, so the lane would wait forever. A dependency that is merely failed
    stays pending, like any unfinished one. Returns the updated document, or None when nothing changed.
    """
    states = {
        doc["lane"]: doc.get("status")
        async for doc in collection.find({"owner": owner, "run": run, "lane": {"$in": list(depends_on)}})
    }
    pending = sorted(dep for dep in depends_on if states.get(dep) != "done")
    if len(pending) == len(depends_on):
        return None
    return await collection.find_one_and_update(
        {"owner": owner, "run": run, "lane": lane, "status": BLOCKED_DEPENDS},
        {"$set": {
            "pending_deps": pending, "status": BLOCKED_DEPENDS if pending else "ready", "updated_at": _now(),
        }},
        return_document=ReturnDocument.AFTER,
    )


async def create_lane(
    collection, *, owner: str, project: str, run: str, lane: str,
    memory_id: str, spec: str, depends_on: List[str], max_retries: int = DEFAULT_MAX_RETRIES,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> Dict[str, Any]:
    """Upsert a lane by its natural key. Returns {"doc", "created", "error"}.

    A retried call with the same spec returns the existing document unchanged
    (``created`` False, no error). The same key with a different spec returns
    an error and leaves the existing document untouched.
    """
    key = {"owner": owner, "project": project, "run": run, "lane": lane}
    hash_ = spec_hash(spec, depends_on)

    existing = await collection.find_one(key)
    if existing is not None:
        if existing.get("spec_hash") != hash_:
            return {"doc": existing, "created": False, "error": "conflict: this lane already exists with a different spec"}
        return {"doc": existing, "created": False, "error": None}

    now = _now()
    new_doc = {
        **key,
        "memory_id": memory_id,
        "spec_hash": hash_,
        "status": BLOCKED_DEPENDS if depends_on else "ready",
        "depends_on": sorted(depends_on),
        "pending_deps": sorted(depends_on),
        "worker_id": None,
        "branch": None,
        "attempt": 0,
        "attempt_floor": 0,
        "max_attempts": max_attempts,
        "retries": 0,
        "max_retries": max_retries,
        "failed_workers": [],
        "lease_expires": None,
        "events": [{"type": "created", "at": now.isoformat()}],
        "created_at": now,
        "updated_at": now,
    }
    try:
        # The pre-check above only rules out a sequential retry; the unique index is
        # what actually rules out a genuine race between two concurrent creators.
        await collection.insert_one(new_doc)
        if depends_on:
            new_doc = await reconcile_lane(
                collection, owner=owner, run=run, lane=lane, depends_on=depends_on,
            ) or new_doc
        return {"doc": new_doc, "created": True, "error": None}
    except DuplicateKeyError:
        doc = await collection.find_one(key)
        if doc.get("spec_hash") != hash_:
            return {"doc": doc, "created": False, "error": "conflict: this lane already exists with a different spec"}
        return {"doc": doc, "created": False, "error": None}


async def get_lane(collection, *, owner: str, run: str, lane: str) -> Optional[Dict[str, Any]]:
    """``run`` (the coordinator's memory id) already determines ``project``, so it is not needed here."""
    return await collection.find_one({"owner": owner, "run": run, "lane": lane})


async def list_lanes(collection, *, owner: str, run: str, status: Optional[str] = None) -> List[Dict[str, Any]]:
    filter_: Dict[str, Any] = {"owner": owner, "run": run}
    if status:
        filter_["status"] = status
    return [doc async for doc in collection.find(filter_).sort("created_at", -1)]


async def update_lane(
    collection, *, owner: str, run: str, lane: str, worker_id: str, attempt: int,
    branch: Optional[str] = None, event: Optional[Dict[str, Any]] = None,
    now: Optional[datetime.datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Record the holder's branch and/or append an event, only while its claim is active.

    The filter is the same fenced test as heartbeat, complete and fail, so a worker whose lease
    expired, or who was superseded by a new attempt, changes nothing. ``status`` and
    ``worker_id`` are not settable here; claim, complete and fail own those. ``$set`` and
    ``$push`` hit different fields, so both land in the one atomic update.
    """
    now = now or _now()
    update: Dict[str, Any] = {"$set": {"updated_at": now}}
    if branch is not None:
        update["$set"]["branch"] = branch
    if event is not None:
        stamped = {**event, "worker_id": worker_id, "attempt": attempt}
        stamped.setdefault("at", now.isoformat())
        update["$push"] = {"events": stamped}
    return await collection.find_one_and_update(
        _active_claim_filter(owner=owner, run=run, lane=lane, worker_id=worker_id, attempt=attempt, now=now),
        update, return_document=ReturnDocument.AFTER,
    )


def _active_claim_filter(
    *, owner: str, run: str, lane: str, worker_id: str, attempt: int, now: datetime.datetime,
) -> Dict[str, Any]:
    return {
        "owner": owner,
        "run": run,
        "lane": lane,
        "status": "claimed",
        "worker_id": worker_id,
        "attempt": attempt,
        "lease_expires": {"$gt": now},
    }


async def heartbeat_lane(
    collection, *, owner: str, run: str, lane: str, worker_id: str, attempt: int,
    lease_seconds: int = LEASE_SECONDS, now: Optional[datetime.datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Extend a live claim's lease. Expired or superseded claims cannot be renewed."""
    now = now or _now()
    return await collection.find_one_and_update(
        _active_claim_filter(owner=owner, run=run, lane=lane, worker_id=worker_id, attempt=attempt, now=now),
        {"$set": {"lease_expires": now + datetime.timedelta(seconds=lease_seconds), "updated_at": now}},
        return_document=ReturnDocument.AFTER,
    )


async def release_dependents(
    collection, *, owner: str, run: str, lane: str, now: Optional[datetime.datetime] = None,
) -> int:
    """One update_many: every blocked lane waiting on ``lane`` stops waiting for it.

    ``lane`` is removed from each one's ``pending_deps``; a lane with nothing left pending becomes
    ``ready`` in the same atomic update, so it is claimable at once. Returns how many lanes changed.
    """
    now = now or _now()
    remaining = {"$filter": {"input": "$pending_deps", "cond": {"$ne": ["$$this", lane]}}}
    result = await collection.update_many(
        {"owner": owner, "run": run, "status": BLOCKED_DEPENDS, "pending_deps": lane},
        [
            {"$set": {"pending_deps": remaining}},
            {"$set": {
                "status": {"$cond": [{"$eq": [{"$size": "$pending_deps"}, 0]}, "ready", "$status"]},
                "updated_at": now,
                "events": {"$concatArrays": [
                    "$events",
                    [{"type": "dependency_done", "lane": lane, "at": now.isoformat()}],
                    {"$cond": [
                        {"$eq": [{"$size": "$pending_deps"}, 0]},
                        [{"type": "ready", "at": now.isoformat()}],
                        [],
                    ]},
                ]},
            }},
        ],
    )
    return result.modified_count


async def complete_lane(
    collection, *, owner: str, run: str, lane: str, worker_id: str, attempt: int,
    now: Optional[datetime.datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Complete a lane only while the matching worker's claim and lease are active."""
    now = now or _now()
    event = {"type": "completed", "worker_id": worker_id, "attempt": attempt, "at": now.isoformat()}
    return await collection.find_one_and_update(
        _active_claim_filter(owner=owner, run=run, lane=lane, worker_id=worker_id, attempt=attempt, now=now),
        {"$set": {"status": "done", "lease_expires": None, "updated_at": now}, "$push": {"events": event}},
        return_document=ReturnDocument.AFTER,
    )


async def fail_lane(
    collection, *, owner: str, run: str, lane: str, worker_id: str, attempt: int, reason: str,
    now: Optional[datetime.datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Fail the holder's attempt, only while its claim and lease are active.

    While the lane has retries left (``retries`` < ``max_retries``) it goes back to ``ready`` with
    the worker cleared and ``retries`` up by one, so the next available worker picks it up; the
    failing worker is appended to ``failed_workers``. With none left it becomes ``failed``. Its
    dependents are untouched either way: a failed lane never leaves their ``pending_deps``.
    One atomic pipeline update; the old document is what every expression below reads.
    """
    now = now or _now()
    retrying = {"$lt": [{"$ifNull": ["$retries", 0]}, {"$ifNull": ["$max_retries", DEFAULT_MAX_RETRIES]}]}
    return await collection.find_one_and_update(
        _active_claim_filter(owner=owner, run=run, lane=lane, worker_id=worker_id, attempt=attempt, now=now),
        [{"$set": {
            "status": {"$cond": [retrying, "ready", "failed"]},
            "retries": {"$cond": [retrying, {"$add": [{"$ifNull": ["$retries", 0]}, 1]}, {"$ifNull": ["$retries", 0]}]},
            "worker_id": {"$cond": [retrying, None, "$worker_id"]},
            "branch": {"$cond": [retrying, None, "$branch"]},
            "lease_expires": None,
            "failure_reason": reason,
            "failed_workers": {"$concatArrays": [{"$ifNull": ["$failed_workers", []]}, [worker_id]]},
            "updated_at": now,
            "events": {"$concatArrays": [
                {"$ifNull": ["$events", []]},
                [{
                    "type": "failed", "worker_id": worker_id, "attempt": attempt, "reason": reason,
                    "retrying": retrying, "at": now.isoformat(),
                }],
            ]},
        }}],
        return_document=ReturnDocument.AFTER,
    )


async def retry_lane(
    collection, *, owner: str, run: str, lane: str, now: Optional[datetime.datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Reopen a terminally failed lane (``failed`` or ``failed_max_retry``) with fresh budgets.

    ``retries`` goes back to 0 and ``attempt_floor`` moves up to the current ``attempt``, so the
    lane gets a whole new ``max_attempts``; ``attempt`` itself never goes down, it is the fencing
    number. Its dependents are still ``blocked_depends`` with this lane in ``pending_deps``, so
    nothing downstream needs re-opening. Returns None unless the lane is in a failed status.
    """
    now = now or _now()
    return await collection.find_one_and_update(
        {"owner": owner, "run": run, "lane": lane, "status": {"$in": list(FAILED_STATUSES)}},
        [{"$set": {
            "status": "ready", "retries": 0, "attempt_floor": {"$ifNull": ["$attempt", 0]},
            "worker_id": None, "branch": None, "lease_expires": None, "updated_at": now,
            "events": {"$concatArrays": [
                {"$ifNull": ["$events", []]}, [{"type": "retried", "at": now.isoformat()}],
            ]},
        }}],
        return_document=ReturnDocument.AFTER,
    )


def _attempts_used() -> Dict[str, Any]:
    return {"$subtract": [{"$ifNull": ["$attempt", 0]}, {"$ifNull": ["$attempt_floor", 0]}]}


def _attempts_left_expr() -> Dict[str, Any]:
    return {"$lt": [_attempts_used(), {"$ifNull": ["$max_attempts", DEFAULT_MAX_ATTEMPTS]}]}


async def expire_lanes(
    collection, *, owner: str, run: str, now: Optional[datetime.datetime] = None,
) -> int:
    """Fail every claimed lane whose lease expired with no attempts left: ``failed_max_retry``.

    A worker that dies without calling fail leaves its lane ``claimed`` until the lease runs out;
    each takeover costs one attempt, so a lane that keeps crashing workers stops after
    ``max_attempts``. One update_many; run it before reading or claiming a run's lanes. Returns
    how many lanes it failed.
    """
    now = now or _now()
    result = await collection.update_many(
        {
            "owner": owner, "run": run, "status": "claimed", "lease_expires": {"$lte": now},
            "$expr": {"$not": [_attempts_left_expr()]},
        },
        {
            "$set": {
                "status": FAILED_MAX_RETRY, "lease_expires": None, "updated_at": now,
                "failure_reason": "lease expired with no attempts left",
            },
            "$push": {"events": {"type": "failed_max_retry", "at": now.isoformat()}},
        },
    )
    return result.modified_count


def blocked_by_failed(docs: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    """For each lane in one run, the terminally failed lanes it is stuck behind.

    Walks ``pending_deps`` upstream through other blocked lanes, so no downstream lane needs to
    store why it is blocked. Lanes not waiting on a failure are omitted.
    """
    by_name = {doc["lane"]: doc for doc in docs}

    def roots(name: str, seen: set) -> set:
        found: set = set()
        for dep in by_name.get(name, {}).get("pending_deps") or []:
            if dep in seen:
                continue
            seen.add(dep)
            state = by_name.get(dep)
            if state is None:
                continue
            if state.get("status") in FAILED_STATUSES:
                found.add(dep)
            elif state.get("status") == BLOCKED_DEPENDS:
                found |= roots(dep, seen)
        return found

    result: Dict[str, List[str]] = {}
    for doc in docs:
        if doc.get("status") == BLOCKED_DEPENDS:
            found = roots(doc["lane"], set())
            if found:
                result[doc["lane"]] = sorted(found)
    return result


async def claim_lane(
    collection, *, owner: str, run: str, worker_id: str, lane: Optional[str] = None,
    lease_seconds: int = LEASE_SECONDS, now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Claim one lane for ``worker_id``. Returns {"doc", "claimed", "resumed", "reason"}.

    With ``lane`` it claims that lane, otherwise the oldest claimable lane in the run. A lane is
    claimable when it is ``ready``, or ``claimed`` with an expired lease (a dead worker). The
    take is one findAndModify with the claimable test in its filter, so of any number of workers
    racing for a lane exactly one wins; the rest get ``claimed`` False. Each take adds one to
    ``attempt``, the fencing number a zombie worker's later writes will be checked against. A
    lane whose lease expired with no attempts left (``max_attempts``, 3 by default) is not
    taken: ``expire_lanes`` fails it as ``failed_max_retry``.

    A worker that already holds a live claim (on ``lane``, or anywhere in the run when ``lane``
    is omitted) gets that claim back unchanged (``resumed`` True), so a retried call is safe.
    """
    now = now or _now()
    await expire_lanes(collection, owner=owner, run=run, now=now)
    base: Dict[str, Any] = {"owner": owner, "run": run}
    if lane:
        base["lane"] = lane

    own = await collection.find_one(
        {**base, "status": "claimed", "worker_id": worker_id, "lease_expires": {"$gt": now}},
    )
    if own is not None:
        return {"doc": own, "claimed": True, "resumed": True, "reason": None}

    # Inside one $set stage every expression reads the document as it was before the update,
    # so both uses of next_attempt below are old attempt + 1.
    next_attempt = {"$add": [{"$ifNull": ["$attempt", 0]}, 1]}
    take = [{"$set": {
        "status": "claimed",
        "worker_id": worker_id,
        "branch": None,
        "lease_expires": now + datetime.timedelta(seconds=lease_seconds),
        "updated_at": now,
        "attempt": next_attempt,
        "events": {"$concatArrays": [
            {"$ifNull": ["$events", []]},
            [{"type": "claimed", "worker_id": worker_id, "at": now.isoformat(), "attempt": next_attempt}],
        ]},
    }}]
    doc = await collection.find_one_and_update(
        {**base, "$or": [
            {"status": "ready"},
            # The attempts test keeps a lane at its cap from being taken in the window after expire_lanes ran.
            {"status": "claimed", "lease_expires": {"$lte": now}, "$expr": _attempts_left_expr()},
        ]},
        take, sort=[("created_at", 1)], return_document=ReturnDocument.AFTER,
    )
    if doc is not None:
        return {"doc": doc, "claimed": True, "resumed": False, "reason": None}

    if not lane:
        return {"doc": None, "claimed": False, "resumed": False, "reason": "no lane in this run is ready to claim"}
    current = await get_lane(collection, owner=owner, run=run, lane=lane)
    if current is None:
        reason = "lane not found"
    elif current.get("status") == "claimed":
        reason = f"lane is held by worker '{current.get('worker_id')}' until {current.get('lease_expires')}"
    else:
        reason = f"lane is not ready (status '{current.get('status')}')"
    return {"doc": None, "claimed": False, "resumed": False, "reason": reason}
