# MongoDB Setup

The default MongoDB seeds and the Docker-friendly setup entry point for dynamic-mcp live in the package, under `src/dynamic_mcp/setup/`.

## What setup creates

- `agent_identities`, `mcp_cache`, `mcp_tools`, `llm_history`, `memory_episodic`, and `memory_semantic` collections
- regular indexes for memory and cache operations, including a unique sparse index on `strategy_key` and `version_seq` (descending) in `memory_semantic`
- memory episodic and semantic vector indexes
- the memory semantic Atlas full-text index
- optional seed records for `mcp_tools` and `memory_semantic`
- optional Airbnb vector index and listing vectors (`--airbnb-vectors`)
- optional development agent identity and HS256 JWT

## Seed files

- `src/dynamic_mcp/setup/seeds/mcp_config.mcp_tools.json` contains the Airbnb, Mflix and shipwreck tool domains.
- `src/dynamic_mcp/setup/seeds/mcp_config.memory_semantic.json` contains 13 shared strategy records. Three of them carry no stored vector; `--load-memory` embeds those with the configured embedding model when it inserts them.

Seed records are `setOnInsert` by default. Use `--replace-tools` or `--replace-memory` only to overwrite matching records.

## MongoDB cluster and sample data

The tool seed carries the placeholder host `demo.mongodb.net`. When setup loads the seed it replaces that host, in every tool domain, with the cluster host from your settings (`MONGO_URL`, or `uri` in the `MONGO_CREDS` secret). To point a domain at another cluster afterwards, change `module_info.url` in its `mcp_tools` document.

The three tool domains read the Atlas sample dataset: `sample_airbnb`, `sample_mflix` and `sample_geospatial`. Load it into the cluster before using them.

`--airbnb-vectors` prepares `sample_airbnb.listingsAndReviews` for the Airbnb vector tools:

- It creates the `listing_vector_index` vector index (1024 dimensions, cosine) on the `embedding` field, with filters on country, market, suburb, beds, bedrooms and property type.
- It embeds the name, summary, description, property, room and bed type, and address of every listing that has no `embedding`, in batches of 100, through the Voyage API.
- It embeds with the same embedding model and credentials as the host (`EMBEDDING_MODEL_ID`; for Voyage, `VOYAGE_API_KEY` or `voyageapikey` in the secret). The vector indexes are 1024-dimensional, so the model must produce 1024-dimension vectors.
- `--airbnb-limit N` embeds at most N listings. Running it again continues with the listings that are still missing a vector.

## Preview and run

```bash
# Export short-lived AWS credentials.
eval "$(aws configure export-credentials --format env)"

# Print the setup phases without modifying MongoDB.
docker compose --profile setup run --rm setup --dry-run

# Create collections and indexes only.
docker compose --profile setup run --rm setup

# Also load the tool and memory seeds.
docker compose --profile setup run --rm setup --load-tools --load-memory

# Create the Airbnb vector index and embed the listings.
docker compose --profile setup run --rm setup --airbnb-vectors

# Create or read a development agent identity and print its JWT.
docker compose --profile setup run --rm setup --seed-agent --agent-name webui_chatuser --token-file /run/tokens/webui_chatuser
```

Settings are read from the environment (the `.env` file through compose; see the main README). The setup container never receives credentials from a seed file.

## Direct execution

The `dynamic-mcp` command, installed with the package, runs the same entry point. Set the environment variables first (`dynamic-mcp init` writes a `.env` template):

```bash
dynamic-mcp setup --dry-run
dynamic-mcp setup --load-tools --load-memory --seed-agent
```
