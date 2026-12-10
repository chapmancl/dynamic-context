# Memory Architecture And Decisions

dynamic-mcp provides a durable memory layer through MCP tools. The `memory`
module serves them at `/memory/mcp`, and it can run without a data domain
(`MCP_MODULES=memory`). It is designed for stateless agents and workers: each
invocation can mount the same typed memory surface, retrieve the relevant
state, and execute against a shared set of contracts.

## Model

Memory is stored in two MongoDB collections, in the database named by the
`memory_db` setting (`MEMORY_DB`, default `mcp_config`):

| Collection | Role |
|---|---|
| `memory_episodic` | Session-bound and short-lived working context. |
| `memory_semantic` | Long-lived facts, preferences, schemas, strategies, and architecture knowledge. |

Every record can carry a `memory_type`, content, structured payload, tags,
entities, importance, decay rate, ownership metadata, and explicit
`related_docs` graph edges. The embedded content supports semantic retrieval;
the payload holds structured state that callers can query without asking a
model to reconstruct it.

## Access Scopes

Scopes are integer levels with explicit visibility rules. The service applies
them on every read through `recall`, `query`, and `list_sessions`,
independently of the model.

| Scope | Visible to | Typical use |
|---:|---|---|
| `0` | Everyone | Shared strategies, public schemas, reusable knowledge. |
| `10` | The agent that wrote it | Agent-private operating state. |
| `20` | The user | Durable user preferences and personal knowledge. |
| `30` | The user; one session only when the call passes `session_id` | Conversation working state (the default). |
| `40` | The user and the agent together; one session only when the call passes `session_id` | Isolated task state. |

The agent identity always comes from the caller's token. The username comes
from the call when it is supplied and from the token otherwise.

On `intake`, the scope also selects the collection: `30` and `40` are written
to `memory_episodic`, and `0`, `10`, and `20` to `memory_semantic`. An update
cannot move a record between collections. Strategies and schemas are always
stored in `memory_semantic`, and `strategy_recall` applies no scope filter, so
a stored strategy is readable by every authenticated caller.

## Recall And Graph Navigation

`recall` searches one or both collections. With a `query` it runs a vector
search; with only `entities` it runs a direct lookup and makes no embedding
call. Results are ranked by a composite score rather than by embedding
similarity alone:

```text
score = 0.6 * relevance
      + 0.3 * importance * exp(-decay_rate * age_in_days)
      + 0.1 / (1 + age_in_days)
```

Matches then expand through their `related_docs` links by breadth-first
traversal, up to `depth` hops (1 by default, 5 at most). Up to five neighbours
are loaded in full and ranked with the direct matches; the rest are returned as
stubs, making a memory graph navigable from a relevant entry point.

The system distinguishes two kinds of retrieval:

- **Recollection** is graded: relevance, importance, and age all matter.
- **Behavior dispatch** is deterministic: once a strategy chain is located,
  the latest version is the authoritative implementation.

This separation lets ordinary knowledge fade appropriately while preventing an
older procedure from silently winning over its replacement.

## Strategies And Versioning

Strategies are long-lived behavioral records, written with `strategy_store`
and read with `strategy_recall`. Storing under an existing name appends a new
version rather than overwriting history: `version_seq` is incremented and the
previous version's `superseded_by` points to the new one. Passing `_id` instead
edits that one version in place.

`strategy_recall` finds strategies three ways: by exact `name`, by `tags`, or
by a `query` that combines vector and full-text search (vector only where
`$rankFusion` is unavailable). The query search covers records whose
`memory_type` is exactly `strategy`; sub-types such as
`strategy:query_function` are reached by name or tag. Historical versions stay
searchable because older wording can still be the best way to locate a concept.
After discovery, each match is resolved to the latest version of its name, the
single authoritative read head. `include_history=true` with a `name` returns
the version history.

This preserves an audit trail and supports questions such as “why did this
behavior change?” without making runtime execution ambiguous. The recall count
(`hit_count`) is carried over to the new version so its usage signal survives a
version rotation.

## Deterministic Query Functions

When the `agent` module is enabled, an agent can define a named, multi-step
query function for an active data domain with `define_query_function` at
`/agent/mcp`. A function is validated before it is stored and may use the
supported read steps: vector, vector with rerank, rerank, text, hybrid,
geospatial, and aggregation. Validation rejects the write stages `$out` and
`$merge` and the code-execution operators `$function`, `$where`, and
`$accumulator`.

A function is saved as `fn_<name>` in the data domain's `mcp_tools` document,
and each definition is also stored as a new version of a
`strategy:query_function` strategy. Functions have a controlled lifecycle:

```text
prod <-> dev <-> disabled -> delete
```

A new function starts in `dev`. `promote_query_function` moves it one step at a
time, and `delete_query_function` removes it only from `disabled`. Defining and
deleting need the `fn_define` token scope; changing the stage needs
`fn_publish`. The stage controls where a function is offered:
`GET /<domain>/llm_tools` and the tool list given to sub-agents include `prod`
functions, `llm_tools` adds `dev` ones with `?stage=dev`, and neither includes
a `disabled` one. A direct MCP call by name is not checked against the stage.

The function builder also verifies that the target domain is active, checks
collection membership when the domain's live collection list is available, and
prevents a function from overwriting a non-function tool.

## Why This Shape

The architecture separates creative authoring from repeatable execution. A
model may use semantic reasoning to author or select a retrieval procedure, but
the stored procedure executes mechanically against typed records. This makes
recurring work inspectable, shareable, and safe to run across stateless workers.

For the broader rationale, see [Memory as a System Primitive](memory-as-a-system-primitive.md).
For the request lifecycle, record contracts, and MCP examples, see
[Memory workflow](memory-workflow.md).