# dynamic-mcp-swarm

Swarm control plane addon for dynamic-context. It runs as the `swarm` module, mounted at `/swarm/mcp`.

## Storage

Two different places, per decision `6b1c64f1d9cf8007d96d7473`:

- **Plans stay in memory.** `task:coordinator` and `task:lane` documents (one planning run, one lane's spec and `depends_on`) are written through the memory module in-process, via `server.call_prefixed`, with the caller's token.
- **Live state is a dedicated MongoDB collection, `swarm_lane_state`.** One document per lane: `status`, `worker_id`, `branch`, `attempt`, `events[]`, keyed by `(owner, project, run, lane)` with a unique index. The addon opens its own connection (`SwarmModule.startup`), reusing the host's settings; in Atlas this collection is meant to sit behind a role scoped to just the swarm collections, which may default to the same role as the shared pod/query role. This supersedes the addon's earlier no-direct-DB-access rule.

Visibility and ownership, for both: records are written at scope 30 (this user), never shared, and the caller cannot choose the scope. `owner` is stamped from the verified token and every read filters on it.

## Tools

- `swarm_coordinator_create` / `swarm_coordinator_get` / `swarm_coordinator_list` — one `task:coordinator` record per planning run.
- `swarm_lane_create` — writes the plan to memory and the live state to `swarm_lane_state` in one call. Idempotent: a retried call with the same `(coordinator, lane_id, spec, depends_on)` returns the existing lane and writes nothing new; the same `(coordinator, lane_id)` with a different spec is a conflict, never a silent overwrite or a duplicate memory document. `status` starts `ready` with no `depends_on`, else `blocked`.
- `swarm_lane_get` / `swarm_lane_list` / `swarm_lane_update` — read and update a lane's live state in `swarm_lane_state`. `lane_update` is one atomic `find_one_and_update`: `$set` on the scalar fields and `$push` on `events` land in the same call, so concurrent updates to different fields no longer clobber each other the way the old memory-payload read-merge-write could.
- `swarm_claim` (attempt fencing, leases, first-claim-wins) is not written yet; it is a later addition on top of `swarm_lane_state`. `lane_update` does not implement it and does not resolve two workers racing for the same lane.

Test it with `python -m unittest discover -s tests` from this folder, once `dynamic-mcp` is installed. Both the lane tools and `lane_state` are tested against mocked MongoDB/memory calls, not a live cluster.
