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
- `swarm_claim(coordinator_id, worker_id, lane_id?)` — atomic first-claim-wins with a 2 minute lease. A lane is claimable when `ready`, or `claimed` with an expired lease (a dead worker). It is one `findAndModify` with that test in its filter, so of N workers racing for a lane exactly one gets `claimed: true`; the rest get `false` and a reason. Each take adds 1 to `attempt`, the fencing number. Without `lane_id` it takes the oldest claimable lane in the run. A worker that already holds a live claim gets it back unchanged (`resumed: true`), so a retry is safe. The result includes the lane's plan (`spec`, `depends_on`) read from memory.
- Not written yet: heartbeat, complete and fail (which will check `attempt` so a worker whose lease expired cannot overwrite the new holder), and promotion of `blocked` lanes to `ready` when their `depends_on` finish. Until then nothing moves a `blocked` lane to `ready` except `swarm_lane_update`, and `lane_update` is a plain write that checks no lease or attempt, so it can overwrite a claimed lane.

Test it with `python -m unittest discover -s tests` from this folder, once `dynamic-mcp` is installed. The lane tools and `lane_state` are tested against mocked memory and MongoDB calls. `tests/test_lane_state_mongo.py` runs the real operations, including racing claims, and is skipped unless `MONGO_TEST_URL` is set, for example to a throwaway container: `docker run -d --rm -p 27099:27017 mongo:7` and `MONGO_TEST_URL=mongodb://localhost:27099`.
