# dynamic-mcp-swarm

Swarm control plane addon for dynamic-context. It runs as the `swarm` module, mounted at `/swarm/mcp`.

## Storage

Two different places, per decision `6b1c64f1d9cf8007d96d7473`:

- **Plans stay in memory.** `task:coordinator` and `task:lane` documents (one planning run, one lane's spec and `depends_on`) are written through the memory module in-process, via `server.call_prefixed`, with the caller's token.
- **Live state is a dedicated MongoDB collection, `swarm_lane_state`.** One document per lane: `status`, `worker_id`, `branch`, `attempt`, `events[]`, keyed by `(owner, project, run, lane)` with a unique index. The addon opens its own connection (`SwarmModule.startup`), reusing the host's settings; in Atlas this collection is meant to sit behind a role scoped to just the swarm collections, which may default to the same role as the shared pod/query role. This supersedes the addon's earlier no-direct-DB-access rule.

Visibility and ownership, for both: records are written at scope 30 (this user), never shared, and the caller cannot choose the scope. `owner` is stamped from the verified token and every read filters on it.

## Tools

- `swarm_coordinator_create` / `swarm_coordinator_get` / `swarm_coordinator_list` — one `task:coordinator` record per planning run.
- `swarm_lane_create` — writes the plan to memory and the live state to `swarm_lane_state` in one call. Idempotent: a retried call with the same `(coordinator, lane_id, spec, depends_on)` returns the existing lane and writes nothing new; the same `(coordinator, lane_id)` with a different spec is a conflict, never a silent overwrite or a duplicate memory document. `status` starts `ready` with no `depends_on`, else `blocked_depends`. The lane's `depends_on` and `pending_deps` (dependencies not yet done) are stored on the state document, so the dependency graph can be walked with one indexed query.
- `swarm_lane_get` / `swarm_lane_list` — read a lane's live state in `swarm_lane_state`.
- `swarm_lane_update(coordinator_id, lane_id, worker_id, attempt, branch?, event?)` — the holder records its branch and/or a progress event. One atomic `find_one_and_update` with the same fenced test as heartbeat, complete and fail, so a worker whose lease expired or who was superseded changes nothing. It cannot change `status` or `worker_id`, and does not renew the lease.
- `swarm_claim(coordinator_id, worker_id, lane_id?)` — atomic first-claim-wins with a 2 minute lease. A lane is claimable when `ready`, or `claimed` with an expired lease (a dead worker). It is one `findAndModify` with that test in its filter, so of N workers racing for a lane exactly one gets `claimed: true`; the rest get `false` and a reason. Each take adds 1 to `attempt`, the fencing number. Without `lane_id` it takes the oldest claimable lane in the run. A worker that already holds a live claim gets it back unchanged (`resumed: true`), so a retry is safe. The result includes the lane's plan (`spec`, `depends_on`) read from memory.
- `swarm_heartbeat(coordinator_id, lane_id, worker_id, attempt)` — renews the lease only when the worker and fencing attempt still match and the existing lease has not expired.
- `swarm_complete(coordinator_id, lane_id, worker_id, attempt)` — atomically marks a lane `done`, clears its lease and appends an event. Requires the current worker, attempt and unexpired lease; a stale or expired claim gets an error and changes nothing.
- `swarm_fail(..., reason)` — same fenced check, but a failed attempt is **retried by default**. While `retries` < `max_retries` (set at `swarm_lane_create`, default 1) the lane goes back to `ready` with `worker_id` and `branch` cleared and `retries` up by one, so the next available worker, not necessarily the same one, claims it; the failing worker is appended to `failed_workers`, which is a record only and does not stop the same worker claiming again. With no retries left the lane becomes `failed`. The result's `retrying` says which. `retries` is separate from `attempt`, which keeps counting every claim as the fencing number. A claim taken over from an expired lease does not count against `max_retries`.
- `swarm_retry(coordinator_id, lane_id)` — a coordinator reopens a terminally `failed` or `failed_max_retry` lane: back to `ready` with `retries` reset to 0 and a new attempt budget. Refused for any other status.
- Dependency flow. `swarm_complete` also runs one `update_many` over the run's `blocked_depends` lanes whose `pending_deps` contains the finished lane: it removes that lane from `pending_deps`, and any lane left with nothing pending becomes `ready` in the same atomic update, so a worker's next `swarm_claim` can take it with no coordinator step. The result reports `dependents_updated`. Only completion removes a lane from `pending_deps`, so a failed lane simply stays there and its dependents stay `blocked_depends`: failure writes nothing downstream, and a retry that completes releases them exactly as a first-time completion would. "Blocked because of a failure" is derived when read: `swarm_lane_list` and `swarm_lane_get` add `blocked_by_failed` to each `blocked_depends` lane, the terminally `failed` lanes found by walking `pending_deps` upstream from it. A lane created after its dependencies already finished is caught up at creation (`reconcile_lane`), so it is not left waiting.
- Lane expiry. A worker that dies without calling `swarm_fail` leaves its lane `claimed` until the lease runs out, and each takeover costs one attempt. `max_attempts` (set at `swarm_lane_create`, default 3) is how many claims a lane gets: once its lease expires with none left, the lane becomes `failed_max_retry` instead of being taken again, so a lane that keeps crashing workers stops. This is lazy: `swarm_claim`, `swarm_lane_list` and `swarm_lane_get` first run one `update_many` (`expire_lanes`) on the run's expired claims, so no background job is needed. `failed_max_retry` is terminal like `failed`: dependents stay `blocked_depends` and `blocked_by_failed` names it. `swarm_retry` reopens either status and gives a whole new `max_attempts` through `attempt_floor`; `attempt` itself never goes down.
- Not written yet: steering a retry away from the worker that just failed it, and worker recycling (below).

## Worker recycling (design, not built)

The addon never starts or stops workers: it has no cluster credentials and does not need any. Recycling is done by Kubernetes. A worker pod's liveness probe asks the swarm whether the worker should be replaced, and when the answer is no, kubelet restarts the container. The pod spec lives outside this repo.

- **Route.** `GET /swarm/worker_health?worker_id=<id>&since=<epoch seconds>`, added through the module's `add_routes` and protected with the same bearer token as the tools, scoped to the caller's `owner`. It answers 200 normally and **410** when the worker should be recycled, with a JSON body giving the reason (`failed_heartbeat` or `lane_failed`), the lane, and when it was flagged. Because the route is token-protected it can say why. A dedicated 410, not 503, so a load balancer or ingress error is never read as "recycle this worker".
- **When a worker is flagged.** Two triggers:
  1. **Failed heartbeats.** The worker held a claim and its lease expired, whether another worker then took the lane over or it reached `failed_max_retry`.
  2. **A lane's failures run out.** The count is per lane, not per worker: when a lane fails with no retries left (the first failure plus its full retry), the workers recorded in that lane's `failed_workers` are flagged. A lane that fails once and then succeeds on a retry flags nobody, and one worker failing different lanes is never flagged by this rule. This reading of "per lane" is the part to confirm.
- **Where the flag lives.** A small `swarm_workers` collection keyed by `(owner, worker_id)` holding `recycle_requested_at`, `reason`, `lane` and `expires_at`. It cannot live on the lane: a retry clears `worker_id`, and a takeover replaces it. Takeovers will record the previous holder (`previous_worker_id`) in the claim update so the old worker can be flagged.
- **No restart loop.** The probe passes `since`, the container's start time. A worker is unhealthy only when `recycle_requested_at` is later than `since`, so a freshly restarted container is healthy until something new goes wrong. A flag also expires (default 10 minutes), so a stale flag cannot kill a worker that was never probed in time.
- **Worker identity.** `worker_id` must be unique per pod (for example the pod name), and stable across container restarts in that pod, so one worker's flag never recycles another.

### Keeping recycling from cascading

Kubernetes already watches the swarm host through `/health`; worker recycling is a separate path and must never feed back into it. The safeguards:

- **Separate from host health.** `worker_health` has no effect on the host's `/health`, readiness or liveness probes. A flagged worker must never make the host look unhealthy.
- **Fail open.** The probe fails only on an explicit 410. A refused connection, timeout, 401, 5xx or an unreachable host all count as healthy. If the swarm host or MongoDB goes down, no worker is recycled, which prevents the whole fleet restarting at once.
- **Observe first.** A setting (off by default, `SWARM_WORKER_RECYCLE=observe|enforce`) lets the route log and report a would-be recycle but still answer 200. Run in `observe` until the flags look right, then switch to `enforce`.
- **A recycle budget.** At most a fraction of the known workers (default 25%, at least one) may be flagged in a 10-minute window; further flags wait until the window clears. Known workers are those that have claimed or heartbeated recently. This keeps one bad run from taking down the pool.
- **One bad lane cannot empty the pool.** A lane is flagged at most once, when its failures run out, and `max_attempts` already caps how many workers it can pass through.
- **Kubernetes side.** Use `initialDelaySeconds` longer than worker start-up, a `failureThreshold` of at least 2, and no readiness dependence on this route. A liveness restart already backs off through `CrashLoopBackOff`, which limits a worker that keeps getting flagged. Liveness kills ignore PodDisruptionBudgets, so the budget above is the real brake.
- **Visible.** Every flag, recycle and budget deferral is written as an event or log line, with its reason, so a mass restart can be traced back.

An illustrative worker pod fragment (the image, token path and `SWARM_URL` are placeholders for your own). The probe passes unless the response is 410:

```yaml
containers:
  - name: worker
    command: ["/bin/sh", "-c", "export WORKER_STARTED_AT=$(date +%s); exec run-worker"]
    env:
      - name: WORKER_ID
        valueFrom: { fieldRef: { fieldPath: metadata.name } }
      - name: SWARM_URL
        value: https://<host>
    livenessProbe:
      initialDelaySeconds: 60
      periodSeconds: 30
      failureThreshold: 2
      exec:
        command:
          - /bin/sh
          - -c
          - >-
            code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5
            -H "Authorization: Bearer $(cat /run/tokens/agent)"
            "$SWARM_URL/swarm/worker_health?worker_id=$WORKER_ID&since=$WORKER_STARTED_AT");
            [ "$code" != "410" ]
```

An exec probe is used because the kubelet's `httpGet` probe only reaches the pod itself, not the swarm host. Still open: whether the recycle budget should count workers per run or across the owner.

Test it with `python -m unittest discover -s tests` from this folder, once `dynamic-mcp` is installed. The lane tools and `lane_state` are tested against mocked memory and MongoDB calls. `tests/test_lane_state_mongo.py` runs the real operations, including racing claims, and is skipped unless `MONGO_TEST_URL` is set, for example to a throwaway container: `docker run -d --rm -p 27099:27017 mongo:7` and `MONGO_TEST_URL=mongodb://localhost:27099`.
