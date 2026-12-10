# Memory Workflow

This guide separates the agent operating loop from the memory service request
path. They are related but not interchangeable: the agent decides when to
recall, ground, and retain knowledge; the memory service enforces scopes,
persists records, performs retrieval, and maintains graph links.

## Operational Workflow

The outer loop is the workflow followed by agents that mount the memory tool
surface. It is not server code. It is written down in the `master_instructions`
strategy, one of the seed records in
[src/dynamic_mcp/setup/seeds](../src/dynamic_mcp/setup/seeds/mcp_config.memory_semantic.json) that
`setup --load-memory` loads. `get_instructions` returns the latest version of
that strategy, or the text in the file named by `AGENT_INSTRUCTIONS_FILE` when
none is stored.

`context_loaded` tells the agent that identity and prior context were supplied
with the prompt. A client application sets it when it loads the user's recent
sessions and preferences before the first turn. Nothing in this package sets
it, and it is not a field or branch inside `MemoryService`.

```mermaid
flowchart TD
    start[Conversation or task begins] --> loaded{context_loaded?}
    loaded -->|Yes| strategy[Select a strategy for the task]
    loaded -->|No| identity[Read identity from auth token]
    identity --> session[Choose session identifier]
    session --> prior[List prior sessions]
    prior --> recall[Recall task context and preferences]
    recall --> strategy

    strategy --> found{Strategy confident?}
    found -->|Yes| playbook[Load playbook and tool contracts]
    found -->|No| fallback[Use fallback or request clarification]
    fallback --> playbook

    playbook --> observe[Observe the request and loaded context]
    observe --> orient[Orient: recall facts or reuse context]
    orient --> decide{Grounded and unambiguous?}
    decide -->|No| clarify[Ask one targeted question or retrieve evidence]
    clarify --> observe
    decide -->|Yes| act[Call a memory or domain MCP tool]
    act --> learn[Retain a useful decision or outcome]
    learn --> done[Return result]
```

The grounding gate is important: retrieved material is evidence to work from,
not permission to fabricate an answer. When the request is ambiguous or recall
does not establish the needed fact, the agent asks a focused question or gathers
more data.

## Memory Service Request Path

The server implementation follows a narrower, deterministic flow. The `memory`
module registers the tools on a dedicated `memory-server` FastMCP instance
mounted at `/memory/mcp`. The tool wrapper takes the agent identity from the
token; the service connects lazily to MongoDB.

| Tool | Purpose |
|---|---|
| `intake` | Store a record, or update one by `_id`. |
| `recall` | Ranked retrieval by query or entities, with graph expansion. |
| `query` | Filtered read, or exact fetch with `ids`. |
| `reflect` | Summarise a session, link records, or set entities. |
| `list_sessions` | Sessions the caller can see, most recent first. |
| `schema_declare` | Declare the payload fields for a named schema. |
| `strategy_store` | Store a new strategy version, or edit one by `_id`. |
| `strategy_recall` | Find strategies by name, tags, or query. |
| `get_instructions` | Return the agent operating instructions. |

These are the names over MCP. The tool list given to sub-agents by the `agent`
module prefixes them with the mount name (`memory_intake`, `memory_recall`),
and an MCP client may add its own server prefix.

```mermaid
flowchart LR
    caller[MCP caller] --> auth[Token check and agent identity]
    auth --> tool{Memory tool}

    tool -->|intake| embed[Embed content when supplied]
    embed --> tier{Scope}
    tier -->|0, 10, 20| semantic[(memory_semantic)]
    tier -->|30, 40| episodic[(memory_episodic)]
    semantic --> result[Structured result]
    episodic --> result

    tool -->|strategy_store or schema_declare| versioned[Embed, then add a version or upsert]
    versioned --> semantic

    tool -->|recall| search[Vector search or direct entity lookup]
    search --> visible[Scope visibility filter]
    visible --> traversal[Traverse related_docs]
    traversal --> rank[Composite score]
    rank --> result

    tool -->|strategy_recall| find[Name, tag, or vector plus full-text search]
    find --> latest[Resolve to latest version]
    latest --> result

    tool -->|reflect| maintain[Summarise a session, link records, or set entities]
    maintain --> result
    tool -->|query, list_sessions, get_instructions| direct[Filtered read]
    direct --> result
```

`recall` is the general-memory path. It uses vector similarity when a query is
provided, supports direct entity lookup without an embedding call, applies
visibility checks, and expands explicit `related_docs` edges. `strategy_recall`
is the behavioral-memory path: strategy text is discovered by name, tag, or
search, then version resolution selects the current authoritative strategy.

A new `intake` record also returns the closest existing records
(`similar_existing`) and flags near-duplicates, so the caller can decide
whether to keep both. The only link `intake` adds by itself is to the parent
record named in `payload.parent_task_id`; other links come from `related_docs`
on the call or from `reflect(operation="link")`.

## Record Contract

Most memory records use the following fields. The `payload` is deliberately
structured; it should hold machine-readable state rather than force clients to
parse prose.

| Field | Purpose |
|---|---|
| `content` | Human-readable, semantically searchable record content. |
| `memory_type` | Classification such as `task`, `session:summary`, `strategy`, or `schema:<name>`. |
| `scope` | Visibility boundary: `0`, `10`, `20`, `30`, or `40`. |
| `username`, `agent_id`, `session_id` | Ownership and provenance inputs for visibility and grouping. |
| `importance`, `decay_rate` | Signals used to rank general-memory recall over time. |
| `tags`, `entities` | Categorization and direct entity retrieval. |
| `payload` | Structured metadata. With `schema_version` set, missing required fields are reported as warnings and the write still succeeds. |
| `related_docs` | Explicit typed edges to other memory records. |

Choose scope intentionally. Shared knowledge belongs at scope `0`; a durable
user preference belongs at `20`; working state for the current conversation
normally belongs at `30`. The server, rather than the model, applies the
visibility boundary when records are read.

## Worked Example

The following sequence records a user decision, makes the relationship to a
follow-up record explicit, and retrieves the resulting context. Values shown as
placeholders should be supplied by the caller's authenticated runtime.

```text
1. intake(
       content="The user prefers concise architecture diagrams with a text fallback.",
       memory_type="preference",
       username="<username>",
       session_id="<session_id>",
       scope=20,
       importance=0.8,
       decay_rate=0.001,
       entities=["documentation", "diagrams"],
       payload={"diagram_format": "mermaid_with_text_fallback"}
   )

2. intake(
       content="Added an operational memory workflow document.",
       memory_type="task:outcome",
       username="<username>",
       session_id="<session_id>",
       scope=30,
       importance=0.6,
       entities=["documentation", "memory workflow"]
   )

3. reflect(
       operation="link",
       memory_ids=["<preference_id>"],
       target_ids=["<outcome_id>"],
       link_relation="informed",
       inverse_relation="resulted_in"
   )

4. recall(
       query="How should the documentation diagrams be presented?",
       username="<username>",
       scope="all",
       entities=["documentation"],
       depth=1
   )
```

The last call uses the preference as the main match and can return its linked
task outcome as a graph neighbor. A client that needs an exact document should
use `query(ids=[...])`; direct ID retrieval is not a semantic search and
does not depend on the wording of a query.

## Retention And Promotion

Use episodic memory for the working trace of a task: observations, decisions,
intermediate results, and a session summary. `reflect(operation="summarise")`
writes that summary as a `session:summary` record and links it to the records
it covers.

Nothing is promoted automatically. To keep a pattern beyond its session, store
it again at a broader scope with `intake`, or as a strategy with
`strategy_store`. Strategies and shared knowledge should be versioned or
explicitly linked rather than silently overwritten, so future agents can both
reuse the current behavior and inspect how it evolved.

See [Memory architecture and decisions](memory-architecture.md) for the
implementation detail and [Memory as a System Primitive](memory-as-a-system-primitive.md)
for the design rationale.
