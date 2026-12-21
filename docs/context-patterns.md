# Context Patterns

How dynamic-mcp controls what goes into a model's context, and what it keeps so
that the same work is not paid for twice in tokens, tool calls, and time.

MongoDB stores, indexes, and searches the records. dynamic-mcp turns that into
a small set of primitives that agents reach through MCP: configured tools,
memory records, scopes, links, and versioned strategies. The patterns below are
ways of combining those primitives.

Every statement here was checked against the code in this repository. Nothing
here was benchmarked in this repository; the measured runs are described in
[Memory As A System Primitive](memory-as-a-system-primitive.md).

## Main Points

1. **MCP management.** Tools are configuration. Which tool groups a host
   serves, which tools a data domain has, what each one is allowed to touch,
   and which tools a given agent sees are all set by config and tokens.
2. **Tools generated at runtime.** An agent can save a multi-step query it has
   worked out as a named function. The host then serves it as an ordinary tool,
   with no restart.
3. **Versioned procedures and feedback loops.** Procedures are stored as
   versioned records called strategies. Using them changes how they rank, and
   authoring a function is a define, test, promote loop.
4. **Caching and general memory.** Several caches sit beside a scoped,
   searchable memory, each for a different kind of repeat.
5. **Fewer tokens through reuse.** An answer, a procedure, or a query that has
   been worked out once is stored and reused, so the model does not rediscover
   it.

## Where Each Piece Runs

| Part | What it is |
|---|---|
| Host | `DynamicMCPServer` and its tool modules: what `docker compose --profile host` runs. |
| Stored instructions | The seed strategies in [src/dynamic_mcp/setup/seeds](../src/dynamic_mcp/setup/seeds/mcp_config.memory_semantic.json), which agents read through `get_instructions` and `strategy_recall`. |

Each behavior below is marked with one of four labels:

- **Implemented**: code in this repository does it.
- **By convention**: a stored instruction tells the agent to do it; no code enforces it.
- **To implement**: the primitives are here; a deployment defines the payload fields and writes the instruction.
- **Not built**: named so that nobody assumes it exists.

## 1. Tools As Configuration

**Problem.** Adding or changing a tool usually means a code change and a
redeploy. Every client sees every tool, and a caller can pass any argument the
function accepts.

**Approach.**

- **Tool groups are modules.** `MCP_MODULES` names the modules a host mounts,
  each at its own `/<name>/mcp` endpoint with its own gate. Another package can
  add a module through an entry point. See [Tool Modules](../README.md#tool-modules).
- **A data domain's tools are one document.** The domain's document in
  `mcp_tools` lists each tool with its description, parameters, and a
  `handler`. The handler is a class that runs the query: `vector_search`,
  `vector_rerank_search`, `rerank_documents`, `rerank_ids`, `text_search`,
  `geospatial_search`, `hybrid_search`, `custom_pipeline`, or `multi_step`.
  Two tools can use the same handler against different collections.
- **The gate serves only configured tools.** A tool that is not in the config
  is neither listed nor callable. A call to one is refused with a reply that
  names the endpoint, so the model can send the call to the right one. The
  description and parameter text the model sees come from the config.
- **The server holds the sensitive arguments.** Values the config sets, such as
  the collection, index, pipeline, or steps, are injected by the server, left
  out of the tool's schema, and cannot be overridden by the caller. `token` and
  `agent_id` are dropped from every incoming call.
- **Token scopes gate operations.** `fn_define` and `fn_publish` control query
  functions; `llm:invoke` controls the embedding and prompt routes.
- **An agent can be given fewer tools.** `run_prompt(tool_names=[...])` starts a
  sub-agent with only the named tools plus the memory tools. A sub-agent cannot
  start another sub-agent.
- **Discovery is an HTTP read.** `GET /tools_config` lists the active domains
  and `GET /<name>/llm_tools` returns a module's tool definitions.

All of this is **implemented** in the host: `server/app.py`, `server/base.py`,
`tool_gate.py`, `mongo_mcp_middleware.py`, and `tools/`.

**Limits.** A function's stage filters `llm_tools` and the tool list given to
sub-agents. It is not applied to the MCP tool list or to the call itself, so a
`dev` or `disabled` function can still be called over MCP by name.

## 2. Tools Generated At Runtime

**Problem.** An agent that needs "search, then group the matches" works it out
with several tool calls, and every intermediate row passes through the model.
The next agent with the same question does it again.

**Approach.** The agent saves the chain once with `define_query_function`
(`agent` module). The function is stored as `fn_<name>` in the domain's
`mcp_tools` document and served by the `multi_step` handler.

- **Steps run on the server.** Each step is one read: vector, vector with
  rerank, rerank, text, hybrid, geospatial, or aggregation. A step's `extract`
  binds values from its rows to a name, and a later step uses them through a
  `{{name}}` placeholder. Only the `output` step's rows are returned; the rows
  in between never reach the model.
- **It is validated first.** Write stages (`$out`, `$merge`) and code operators
  (`$function`, `$where`, `$accumulator`) are rejected. The domain must be
  active, and the function cannot replace a tool that is not a function.
- **It is callable without a restart.** On every call the host reads that
  tool's entry from the config in MongoDB, so a new, changed, or deleted
  function takes effect on the next call, on every host.
- **The caller supplies only declared parameters.** The steps come from the
  stored config and never from the call.
- **Each definition is a version.** It is also stored as a
  `strategy:query_function` strategy, so earlier definitions stay readable.
- **It moves through stages.** A new function starts in `dev`, and
  `promote_query_function` moves it one step along
  `prod <-> dev <-> disabled`.

The seed data includes three examples: `fn_airbnb_price_map`,
`fn_shipwreck_hazard_map`, and `fn_shipwrecks_by_hazard`. The first, abridged:

```json
{
  "handler": "multi_step",
  "stage": "prod",
  "steps": [
    {
      "name": "ranked",
      "uses": "vector_search",
      "collection": "listingsAndReviews",
      "query_text": "{{query_text}}",
      "index": "listing_vector_index",
      "vector_path": "embedding",
      "filters": [["address.market", "{{market}}"]],
      "limit": 40,
      "extract": {"listing_ids": {"field": "_id", "mode": "list"}}
    },
    {
      "name": "render",
      "uses": "aggregate",
      "collection": "listingsAndReviews",
      "pipeline": [{"$match": {"_id": {"$in": "{{listing_ids}}"}}}]
    }
  ],
  "parameters": {
    "query_text": {"type": "string"},
    "market": {"type": "string", "default": ""}
  },
  "required": ["query_text"],
  "output": "render"
}
```

All of this is **implemented**: `agent/function_builder.py`,
`tools/multi_step.py`, and the on-call refresh in `mongo_mcp_middleware.py`.
The stored `query_function_authoring_guide` strategy tells an agent how to
write one.

**Limits.** The stage is not checked when a function is called (see section 1).
A function that uses an added step kind only runs on hosts that registered that
step.

## 3. Versioned Procedures

**Problem.** When a procedure lives in a prompt or in code, changing it means a
redeploy, the old and new wording can both be in circulation, and there is no
record of what changed.

**Approach.** A procedure is a strategy: a named record in `memory_semantic`.

- **Prose and structure are separate.** `content` is the instruction text; it
  is embedded and searched. `payload` holds what code reads, such as the list
  of `tools` the procedure needs and a `playbook`.
- **Storing under an existing name adds a version.** The earlier version stays,
  marked with the version that replaced it.
- **Recall returns the current version.** A search can match the wording of any
  version, and the result is then resolved to the latest one.
- **The operating instructions are a strategy.** `get_instructions` returns
  the latest `master_instructions`, so agent behavior changes by storing a new
  version, with no redeploy.
- **A strategy names its tools.** The `run_prompt` workflow is: recall a
  strategy, pass its id as `memory_id` and its `payload.tools` as `tool_names`.
- **A strategy can be run by key.** `POST /<domain>/prompt/<strategy_key>`
  starts a sub-agent with the latest version already in its prompt and its
  `payload.tools` as the tool list, so no recall call is spent. The body
  carries the `context` to work on. The tools can belong to any data domain;
  a call to a domain on another host goes over HTTP through `MONGO_MCP_ROOT`.
- **A result can skip the model.** In a run the host starts
  (`POST /<domain>/prompt/<strategy_key>` or `run_prompt`), a model can pass
  `bypass=true` on a tool that returns a large or visual result, such as a map.
  The run keeps the full result in an `artifacts` list on its output, which is
  the reply of the route and part of the run's `llm_history` record. The model
  receives only an acknowledgment with the item count and the result's
  `summary` object, if it has one. An error result always goes to the model.
  `run_prompt` replies with only the number of artifacts, because its reply goes
  to the caller's model. The memory and agent tools are never bypassed. On a
  plain MCP call the host accepts `bypass` and ignores it, since the only
  channel back to the caller is its model; a web UI that strips the flag itself
  keeps its own rendering path.
- **A strategy can extend another.** With `payload.extends`, recall adds the
  parent's playbook to the result.

Versioning, recall, and `get_instructions` are **implemented** in
`memory/memservice.py`, and the run-by-key route in `server/query_module.py`.
Bypass is **implemented** in `agent/bypass.py` and `agent/prompt_agent.py`.
Setup can load thirteen seed strategies, including
`master_instructions`, `strategy_authoring_guide`, `strategy_governance`,
`strategy_not_found_fallback`, `recall_failure_escalation`, and
`query_function_authoring_guide`.

**Limits.** `strategy_recall` applies no scope filter. The search by query
covers records typed exactly `strategy`. The rules in `strategy_governance`
(check for overlap before writing, ask before a shared write) are **by
convention**. A run by key always uses the latest version and the caller's
token, so whoever can store a version decides what the key does. With
`IS_LOCAL=true` a host offers a sub-agent only its own domain's tools.

## 4. Feedback Loops

**Problem.** Stored knowledge that is never corrected or ranked by use becomes
a larger pile of notes, and an author who cannot test a tool at once ships it
untested.

**Approach.** Each loop below is short: something is used, a signal is
recorded, and the next call sees the result.

| Loop | Signal | Effect | Status |
|---|---|---|---|
| Strategy use | A search by query adds one to the top result's `hit_count`. | The count raises that strategy's score in later searches (by 0.2 at 100 hits) and orders tag-only results. A new version inherits the count. | Implemented |
| Record use | `recall` and `query` update `access_count` and `last_accessed`. | Recorded only. Memory ranking does not use them. | Implemented |
| Reconcile on write | A new `intake` record returns its five closest existing records and flags any at 0.92 similarity or above. | The writer decides whether to keep both. | Implemented |
| Supersede | Storing a strategy under an existing name. | Later recalls return the new version. | Implemented |
| Author, test, promote | `define_query_function` returns the validation errors, or the collection's available indexes on success. | The function is callable at once in `dev`, then promoted. | Implemented |
| Background run | `run_prompt(wait=false)` writes an `agent:run` status record, adds a heartbeat every 30 seconds, and sets the final status with a 500-character preview. | The parent reads progress with `query(ids=[...])` instead of holding the run open. | Implemented |
| Per-turn loop | Observe, orient, decide, act, learn, with a grounding gate before answering. | Written in `master_instructions`. | By convention |
| Approval before a shared write | Offer a durable shared write to the user first. | Written in `strategy_governance`. | By convention |

**Limits.**

- There is no outcome signal. `hit_count` records that a strategy was
  retrieved, not that it worked.
- The server does not check freshness; age only lowers a record's rank. How
  long a kept answer stays good is a payload-and-instructions pattern, described
  in [section 6](#freshness-what-to-keep-and-for-how-long).
- Merging duplicates and retiring unused records are **not built**.
- Nothing saves a strategy automatically. Strategies come only from explicit
  `strategy_store` calls.

## 5. Caching

**Problem.** Different things repeat at different rates. One cache with one
rule fits only one of them.

| Cache | Keyed by | Lifetime | Setting |
|---|---|---|---|
| Query embeddings | Embedding model plus the query text | 30 days, in `mcp_cache` | `EMBED_CACHE` (on), `EMBED_CACHE_TTL` |
| Rerank results | Rerank model, query, candidate documents, and result count | 30 days, in `mcp_cache` | `RERANK_CACHE` (on), `RERANK_CACHE_TTL` |
| Prompt prefix | The system prompt, the tool definitions, and the history up to the latest message | Held by the model provider | `ENABLE_CACHE_POINTS` (on) |

Only query embeddings are cached; the embedding of stored content is not. A
cached rerank holds positions and scores, not the document text. The history
checkpoint is added only once the conversation passes the model's minimum
cacheable size.

All three are **implemented** in `bedrock_client.py`.

**Limits.** The embedding and rerank caches expire by time only and match only
an identical input. The host does not cache tool responses, and it does not
cache the tool config, which is read on every call because it can change at
any time.

## 6. General Memory

Memory is the durable part: scoped records with content, a structured payload,
entities, and typed links, ranked on recall by relevance, importance, and age.
It holds what was learned (facts, decisions, session summaries) and, as
strategies, how to do things.

It is covered in [Memory Architecture And Decisions](memory-architecture.md)
and [Memory Workflow](memory-workflow.md).

### Freshness: What To Keep And For How Long

**Problem.** Some answers can be reused until they are replaced, some only for
a period, and some must be read from the source every time. One rule for all
of them is wrong for most of them.

**Approach.** The AI makes the decision, from two things it can read:

- **A strategy states the policy.** For each kind of data it says whether an
  answer may be kept and how long a kept answer stays fresh. Because it is a
  strategy, changing the policy is a new version, with no redeploy.
- **The record's payload carries the facts.** When the answer was fetched, how
  long it is good for, and the tool call that produces it again.

A policy might read, for example:

| Kind of data | Keep? | Fresh for |
|---|---|---|
| Reference data that changes by release | Yes | Until replaced |
| Aggregated counts | Yes | 24 hours |
| Live prices or availability | No | Always read from the source |

And a kept answer's payload:

```json
{
  "fetched_at": "2026-11-24T15:00:00Z",
  "fresh_for_hours": 24,
  "source": {
    "tool": "AirbnbSearch_aggregate_query",
    "arguments": {"collection": "listingsAndReviews", "pipeline": ["..."]}
  }
}
```

These field names are examples. Nothing in the server reads them.

The agent then follows the policy on each request:

1. Look for a kept answer before doing the work.
2. If one is found and still inside its window, use it.
3. If it is stale, run the stored tool call again and update the record in
   place.
4. If the policy says never keep, read from the source and store nothing.

This pattern is **to implement**. The pieces it stands on are **implemented**:

- A record's payload is stored as structured fields and returned with the
  record.
- `recall(entities=[...], memory_types=[...])` finds a kept answer without an
  embedding call.
- `intake(_id=...)` with no `content` replaces the payload without embedding
  again, and the server stamps `updated_at` on every write.
- `schema_declare` with `schema_version` on the write returns a warning when a
  required freshness field is missing.
- The policy is versioned like any other strategy.

**Limits.**

- The server does not act on these fields. A stale record is still returned
  and ranked as usual; the agent has to compare the times.
- Freshness and decay are separate. `decay_rate` lowers a record's rank with
  age and never expires it.
- An update by `_id` sets `memory_type`, `importance`, and `decay_rate` to
  their defaults unless the call passes them.
- A process that reads these fields and refreshes records, or adjusts the
  windows, by itself is **not built**.

## 7. Paying Once

Each pattern above keeps something so it does not have to be produced again.

| What is kept | What it saves | Where |
|---|---|---|
| A query function | The tool calls to work the query out again, and the intermediate rows in the model's context. | Section 2 |
| A strategy and its tool list | Working out the procedure again, and the definitions of tools the task does not need. | Section 3 |
| A memory record | Asking or researching again, for as long as the answer is fresh. Recall returns the top-ranked records without their embeddings, and neighbors beyond the first five as short stubs. | Section 6 |
| A sub-agent's result | The parent holds the sub-agent's final text, or a status record id with `wait=false`, and none of its tool results. | Sections 1 and 4 |
| A query embedding or rerank result | The repeated call to the embedding or rerank service. | Section 5 |
| A prompt prefix | Reprocessing of the unchanged prefix by the provider. The tokens are still sent. | Section 5 |

Two guards limit what a single call can add. A tool result that would overflow
the model's context is replaced with a notice asking the agent to page the
request and keep the pages in memory. A `recall` with only `entities`, and an
update without `content`, make no embedding call.
