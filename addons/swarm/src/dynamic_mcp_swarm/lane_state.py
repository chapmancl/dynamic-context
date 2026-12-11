"""Runtime lane state: swarm_lane_state, a dedicated MongoDB collection for one lane's
live status, owner, worker and events — separate from the task:lane plan document in
memory, which keeps only the spec and depends_on (decision 6b1c64f1d9cf8007d96d7473).

Natural key: (owner, project, run, lane), unique. ``run`` is the owning coordinator's
memory id. Creating a lane is an upsert on that key with $setOnInsert, so a retried
create returns the existing lane unchanged; the same key with a different spec is a
conflict, never a silent overwrite (the addendum to 6b1c64f1d9cf8007d96d7473).

This is a minimal atomic store: natural-key dedup, a single-document conditional
update, and the claim (a conditional findAndModify that takes a ready lane, or one whose
lease has expired, and bumps its attempt number). Heartbeat, complete and fail, which
check that attempt number, are later work on top of this collection.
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


async def create_lane(
    collection, *, owner: str, project: str, run: str, lane: str,
    memory_id: str, spec: str, depends_on: List[str],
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
        "status": "blocked" if depends_on else "ready",
        "worker_id": None,
        "branch": None,
        "attempt": 0,
        "lease_expires": None,
        "events": [{"type": "created", "at": now.isoformat()}],
        "created_at": now,
        "updated_at": now,
    }
    try:
        # The pre-check above only rules out a sequential retry; the unique index is
        # what actually rules out a genuine race between two concurrent creators.
        await collection.insert_one(new_doc)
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
    collection, *, owner: str, run: str, lane: str,
    status: Optional[str] = None, worker_id: Optional[str] = None, branch: Optional[str] = None,
    event: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Atomically update one lane's scalar fields and/or append an event.

    $set and $push target different top-level fields, so both apply in one
    update_one call with no write lost — unlike the old memory-payload
    read-merge-write this replaces.
    """
    set_fields: Dict[str, Any] = {"updated_at": _now()}
    if status is not None:
        set_fields["status"] = status
    if worker_id is not None:
        set_fields["worker_id"] = worker_id
    if branch is not None:
        set_fields["branch"] = branch
    update: Dict[str, Any] = {"$set": set_fields}
    if event is not None:
        stamped = dict(event)
        stamped.setdefault("at", _now().isoformat())
        update["$push"] = {"events": stamped}
    return await collection.find_one_and_update(
        {"owner": owner, "run": run, "lane": lane}, update, return_document=ReturnDocument.AFTER,
    )


async def claim_lane(
    collection, *, owner: str, run: str, worker_id: str, lane: Optional[str] = None,
    lease_seconds: int = LEASE_SECONDS, now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """Claim one lane for ``worker_id``. Returns {"doc", "claimed", "resumed", "reason"}.

    With ``lane`` it claims that lane, otherwise the oldest claimable lane in the run. A lane is
    claimable when it is ``ready``, or ``claimed`` with an expired lease (a dead worker). The
    take is one findAndModify with the claimable test in its filter, so of any number of workers
    racing for a lane exactly one wins; the rest get ``claimed`` False. Each take adds one to
    ``attempt``, the fencing number a zombie worker's later writes will be checked against.

    A worker that already holds a live claim (on ``lane``, or anywhere in the run when ``lane``
    is omitted) gets that claim back unchanged (``resumed`` True), so a retried call is safe.
    """
    now = now or _now()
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
        {**base, "$or": [{"status": "ready"}, {"status": "claimed", "lease_expires": {"$lt": now}}]},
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
