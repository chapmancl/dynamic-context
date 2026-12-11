# dynamic-mcp-swarm

Swarm control plane addon for dynamic-context. It runs as the `swarm` module, mounted at `/swarm/mcp`.

The addon has no database access of its own. It calls the memory module in-process, via `server.call_prefixed`, with the caller's token. Lane and coordinator state lives in plain memory documents (`task:lane`, `task:coordinator`) — there are no new MongoDB collections.

## Tools

- `swarm_coordinator_create` / `swarm_coordinator_get` / `swarm_coordinator_list` — one `task:coordinator` record per planning run.
- `swarm_lane_create` / `swarm_lane_get` / `swarm_lane_list` / `swarm_lane_update` — `task:lane` records under a coordinator. `lane_create` sets `status` to `ready` when it has no `depends_on`, else `blocked`. `lane_update` is a read-merge-write (not atomic, not a claim).
- `swarm_claim` (atomic first-claim-wins) is not written yet; it will build on `lane_list`/`lane_update` to make claiming a lane race-safe.

Memory visibility: coordinator and lane records default to `scope=0` (shared), since swarm workers are separate automated agents that may not share the coordinator's own token identity.

Test it with `python -m unittest discover -s tests` from this folder, once `dynamic-mcp` is installed.
