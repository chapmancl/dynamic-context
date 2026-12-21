# dynamic-context

An MCP server for MongoDB whose tools are defined by configuration. It gives
agents two things over the Model Context Protocol:

- **Query tools for a MongoDB data domain.** Vector, text, hybrid, geospatial,
  rerank, and aggregation searches, each defined by a config document stored in
  MongoDB instead of by code.
- **A memory layer.** Scoped, searchable, versioned memory stored in MongoDB.
  It can also run by itself, with no data domain.

The Python package in this repository is `dynamic-mcp`, imported as
`dynamic_mcp`.

## Tool Modules

The host serves the built-in modules `query`, `memory` and `agent`. Other
modules ship as addons, installed from the `dynamic_mcp.modules` entry-point
group. Each addon declares an `AddonInfo` and is validated at startup. See
[addons/README.md](addons/README.md) for the contract.

> This project continues
> [MongoMCP](https://github.com/chapmancl/mongo-examples/tree/main/MongoMCP)
> from the `mongo-examples` repository. Version 4.0.0 is its first release as
> a standalone project.

## Main Points

- **MCP management.** Tools are configuration. Tool groups are chosen by
  `MCP_MODULES`, a data domain's tools are one MongoDB document, and the server
  holds the arguments a caller must not set.
- **Tools generated at runtime.** An agent can save a multi-step query it has
  worked out as a named function. The host serves it as a tool with no restart,
  and the intermediate rows never reach the model.
- **Versioned procedures and feedback loops.** Procedures are stored as
  versioned strategies. Use changes how they rank, and a new function goes
  through define, test, promote.
- **Caching and general memory.** Query embeddings, rerank results,
  and prompt prefixes are cached, each on its own terms, beside a scoped memory of facts,
  decisions, and session summaries.
- **Fewer tokens through reuse.** An answer, a procedure, or a query that has
  been worked out once is kept and reused, so the model does not rediscover it.

[Context Patterns](docs/context-patterns.md) describes each of these, where it
lives in the code, and what is not built.

## What Is In This Repository

| Path | Contents |
|---|---|
| `src/dynamic_mcp/` | The Python package (`dynamic_mcp`): the `dynamic-mcp` command, the host, tool modules, query handlers, the memory service, setup and its seeds, and token checks. |
| `setup/` | Only the [setup guide](setup/README.md); the setup code and seed files are in `src/dynamic_mcp/setup/`. |
| `docs/` | Design documents: the context patterns and the memory layer. |
| `deploy/` | Terraform for EKS: `cluster/` (network, EKS Auto Mode, IAM, ECR) and `app/` (the pods and load balancers). |
| `tests/` | The test suite, run against the built wheel. |

## Documentation

- [Context patterns](docs/context-patterns.md): the implemented patterns, where each lives in the code, and its limits.
- [Memory architecture and decisions](docs/memory-architecture.md): data model, scopes, recall, strategies, and query functions.
- [Memory workflow](docs/memory-workflow.md): the agent loop, the service request path, the record contract, and a worked example.
- [Memory as a system primitive](docs/memory-as-a-system-primitive.md): the design rationale.
- [MongoDB setup](setup/README.md): collections, indexes, seeds, and agent identities.
- [AGENTS.md](AGENTS.md): a guide for an AI agent that configures and checks a deployment with you.

## The dynamic-mcp Command

Installing the package adds one command with four subcommands:

```bash
dynamic-mcp init                # write a .env template into the current directory
dynamic-mcp check               # check the settings and every credential; never prints a secret
dynamic-mcp setup [options]     # create collections, indexes and seeds in MongoDB
dynamic-mcp serve [--host 0.0.0.0] [--port 8000]   # start the MCP host
dynamic-mcp check --host http://localhost:8000 --token-file <file>   # check a running host
```

Settings come from environment variables only. `dynamic-mcp init` writes every
variable with its default.

| Setting | Meaning |
|---|---|
| `MONGO_URL` | The cluster host only, for example `cluster0.abcde.mongodb.net` |
| `MONGO_AUTH` | `password` (default): `MONGO_USERNAME` and `MONGO_PASSWORD` sign in. `aws`: MongoDB IAM auth, no password |
| `VOYAGE_API_KEY` | The Voyage key for embeddings and reranking |
| `MONGO_CREDS` | Optional: a secret holding any of `username`, `password`, `uri` and `voyageapikey`. The variables above override it |

`MONGO_CREDS` names the secret, and its form chooses the store:

| `MONGO_CREDS` | Store | Extra |
|---|---|---|
| unset | None; everything comes from the variables | none |
| `arn:aws:secretsmanager:...` or a secret name such as `team/mongo` | AWS Secrets Manager; a name uses `AWS_REGION` | `[aws]` |
| `https://<vault>.vault.azure.net/secrets/<name>` | Azure Key Vault, signed in with `DefaultAzureCredential` | `[azure]` |

`MONGO_AUTH=aws` takes the IAM role from the AWS credential chain: environment
variables, the default profile (including an SSO session) or, on EKS, the
pod's role. The role must be mapped to a database user in Atlas. Compose mounts
`~/.aws` into the containers for this.

Host settings (`MCP_MODULES`, `MCP_TOOL_NAME`, `MCP_AUTH_ENABLED`,
`MONGO_MCP_ROOT`, `IS_LOCAL`, `LOG_LEVEL`) and model settings (`LLM_*`,
`EMBEDDING_MODEL_ID`, `RERANK_MODEL_ID`) are listed in the generated `.env`.

## Run With Docker

The host, setup, and tests all run through Docker Compose, so Python does not
need to be installed locally. You need Docker Desktop, a MongoDB Atlas cluster,
and its credentials in `.env`, in a secret named by `MONGO_CREDS`, or through
an AWS IAM role (`MONGO_AUTH=aws`).

There are two ways to get the image. Both use the same compose file and
commands:

- **Published image** (default). Compose pulls
  `ghcr.io/chapmancl/dynamic-context:latest`, built for every release with the
  `aws` and `azure` extras for `linux/amd64` and `linux/arm64`. Pin a release
  with `DYNAMIC_MCP_IMAGE=ghcr.io/chapmancl/dynamic-context:4.0.1` in `.env`.
  Without a clone you need only `docker-compose.yml` and a `.env`:

  ```bash
  curl -fsSLO https://raw.githubusercontent.com/chapmancl/dynamic-context/master/docker-compose.yml
  docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" -w /work ghcr.io/chapmancl/dynamic-context:latest dynamic-mcp init
  ```

- **Build from source**, in a clone, when you change the code, need other
  extras, or cannot pull from `ghcr.io`. Set `DYNAMIC_MCP_IMAGE=dynamic-mcp:local`
  in `.env` so a local build is never mixed up with a pulled release, choose
  the extras with `CLOUD_EXTRA`, and add `--build` to the first compose command
  (and after every code change).

### 1. Configure

Create `.env` from the packaged template, with `dynamic-mcp init` in an
installed environment or by copying `src/dynamic_mcp/env.example`:

```bash
cp src/dynamic_mcp/env.example .env
```

Fill in the variables for your mode (see
[The dynamic-mcp Command](#the-dynamic-mcp-command)). `MONGO_URL`, or the `uri`
in the secret, is your cluster host only, without `mongodb+srv://`.

The tool seed carries the placeholder host `demo.mongodb.net`. Setup replaces
it with your cluster host in every tool domain it loads. To point one domain at
a different cluster, change `module_info.url` in its `mcp_tools` document. If
you import the seed file yourself instead of running setup, change the host in
each record first.

`.env` is excluded from Git and from the Docker build context. Exported AWS
credentials are short-lived and passed to the containers through their
environment; do not save them in `.env`.

### 2. Set Up MongoDB

Setup creates the collections, the regular indexes, and the memory Atlas
indexes. It can also load the tool and strategy seeds and create an agent
identity. `--token-file` writes that agent's token to a file instead of the
screen; compose mounts the git-ignored `.tokens/` folder at `/run/tokens` for it.

```bash
# With an AWS SSO profile, run `aws sso login` first; compose mounts ~/.aws.
# Check the settings and credentials, then preview the setup phases.
docker compose --profile setup run --rm --entrypoint dynamic-mcp setup check
docker compose --profile setup run --rm setup --dry-run

# Create collections and indexes, then seed tools, memory strategies and an identity.
docker compose --profile setup run --rm setup \
  --load-tools --load-memory --seed-agent --token-file /run/tokens/agent

# Optional: make the Airbnb sample data searchable by meaning.
docker compose --profile setup run --rm setup --airbnb-vectors
```

The three seeded tool domains read the Atlas sample dataset (`sample_airbnb`,
`sample_mflix`, `sample_geospatial`), so load it into the cluster first.
`--airbnb-vectors` creates the `listing_vector_index` vector index on
`sample_airbnb.listingsAndReviews` and writes an `embedding` to every listing
that has none. It embeds about 5,500 listings with the configured
`EMBEDDING_MODEL_ID`, which must produce 1024-dimension vectors; add
`--airbnb-limit 200` to try a subset first. A stopped run continues where it
left off.

Use `--replace-tools` or `--replace-memory` only when an existing seed should be
overwritten. They are separate opt-in flags. See [setup/README.md](setup/README.md)
for the other options.

### 3. Start The Host

```bash
# Published image; from source, add --build.
docker compose --profile host up -d mcp-host

# In another terminal: check the running host with the agent token.
docker compose --profile setup run --rm --entrypoint dynamic-mcp setup \
  check --host http://mcp-host:8000 --token-file /run/tokens/agent
```

The host listens on port 8000. Outside Docker, `dynamic-mcp serve` starts the
same host. `GET http://localhost:8000/health` reports its
status. Each enabled module serves MCP at `http://localhost:8000/<name>/mcp`,
for example `/memory/mcp`, and expects the agent token as a bearer token. Which
modules are mounted is set by `MCP_MODULES` (see [Tool Modules](#tool-modules)).

Token checking on the MCP endpoints has two modes, set by `MCP_AUTH_ENABLED`:

- `true` (default): every token is verified against the agent's key in the
  `agent_identities` collection.
- `false`: the host checks nothing and reads the identity and scopes from the
  token as sent. Use it only when a gateway in front of the host has already
  validated the token, for example Cognito with API Gateway. Never expose a
  host in this mode directly.

### Run The Tests

```bash
docker compose --profile dev run --build --rm package-tests
```

The test image installs the built wheel and does not include the source tree.

## Deploy To EKS

`deploy/` holds two Terraform stacks. Get the Docker flow working first: setup
and the checks still run from your machine.

- **`deploy/cluster`** creates an EKS Auto Mode cluster, an ECR repository and
  a pod IAM role, plus the roles and the optional S3 bucket for addons. It uses
  an existing VPC when you set `vpc_id` and subnet ids, and otherwise creates a
  VPC with one NAT gateway.
- **`deploy/app`** runs one pod per data domain (`MCP_MODULES=query`), one
  pod for memory and the agent tools, and one pod per addon. A public load
  balancer routes `/<Domain>` to its domain pod and everything else to the
  memory and agent pod. An internal load balancer with the same routes is each
  pod's `MONGO_MCP_ROOT`, so a sub-agent can call any domain.

```bash
# 1. Cluster, registry and pod role.
cd deploy/cluster
cp terraform.tfvars.example terraform.tfvars    # edit: region, vpc_id, secret_arns
terraform init && terraform apply
$(terraform output -raw kubeconfig_command)

# 2. The host image. With the published image, set image in step 3 to
#    ghcr.io/chapmancl/dynamic-context:4.0.1 and skip this step. From source,
#    build and push to the stack's ECR repository, tagged with the version.
REPO=$(terraform output -raw ecr_repository_url)
# From WSL with Docker Desktop, run `export DOCKER_CONFIG=$(mktemp -d)` first: the
# Windows credential helper rejects ECR logins. Delete that folder after the push.
aws ecr get-login-password --region <region> | docker login --username AWS --password-stdin ${REPO%%/*}
docker build --platform linux/amd64 --target mcp-host -t $REPO:4.0.1 ../..
docker push $REPO:4.0.1

# 3. The pods.
cd ../app
cp terraform.tfvars.example terraform.tfvars    # edit: image, domains, allowed_cidrs, env
terraform init && terraform apply
```

Then, in Atlas:

- With `MONGO_AUTH=aws`, add a database user in Atlas (Database Access, AWS
  IAM, type IAM Role) for the `pod_role_arn` output, the role ending in
  `-pod`. Not the `-node` or `-cluster` role: the pods sign in as `-pod`.
- Add `nat_public_ips` to the IP access list.

Terraform state stores every value, so `env` in `deploy/app/terraform.tfvars`
refuses keys that look secret. The app stack reads the secrets themselves
(`MONGO_USERNAME`, `MONGO_PASSWORD`, `VOYAGE_API_KEY`, `LLM_PROVIDER_API_KEY`)
from the repository's `.env`, the same file the Docker flow uses, and writes
them to the Kubernetes secret `dynamic-mcp` as write-only values that never
enter state. Change a key in `.env` and apply again; the pods restart with it.
With `MONGO_CREDS`, keep them in that secret instead.

Check the deployment with the agent token from setup. The public address
answers `/tools_config` from the memory pod, so name the data domain to check:

```bash
dynamic-mcp check --host $(terraform output -raw public_url) --token-file .tokens/agent --domain AirbnbSearch
```

The public load balancer accepts only `allowed_cidrs`. Set `certificate_arn`
to serve HTTPS, and keep `MCP_AUTH_ENABLED=true`, the default.

### Addons on EKS

Each addon runs as its own deployment, with its own image, replica count,
service account and IAM role. `addons = {}`, the default, adds nothing. Add an
entry to `addons` in `deploy/app/terraform.tfvars` to run one:

```hcl
addons = {
  files = {
    image = "ghcr.io/chapmancl/dynamic-context-files:latest"
    env   = { FILES_ROOT = "s3://<bucket>/dynamic-context/" }
  }
}
```

- **Names.** An addon name is lowercase letters and digits, starting with a
  letter. It cannot be `memory`, `agent`, `core` or a data domain's name.
- **Routing.** `/<addon>` is routed to the addon's pod on both load balancers,
  ahead of the catch-all. The pod runs as the service account
  `dynamic-mcp-<addon>`.
- **No database.** An addon pod gets only `MCP_MODULES` (the entry's `modules`,
  by default the addon name), `MCP_AUTH_URL`, `AWS_REGION`, `LOG_LEVEL`,
  `MCP_AUTH_ENABLED=true` and the entry's own `env`. It does not get the shared
  settings or the secret, so it has no MongoDB, Voyage or model settings and
  needs no database user in Atlas. It checks tokens through the memory and
  agent pod: `MCP_AUTH_URL` is that pod's `/auth/verify` on the internal load
  balancer.
- **Sub-agents.** The memory and agent pod and the data-domain pods get
  `MCP_REMOTE_MODULES`, the addon names, so sub-agents are offered the addon's
  tools.
- **Sizing.** Each entry sets `replicas` (default 1) and may set `cpu_request`,
  `memory_request` and `memory_limit`; they default to the stack's values.
- **Secrets.** `env` refuses keys that look secret, for the reason given above.

An addon pod has no AWS access unless the cluster stack grants it. Do that in
`deploy/cluster/terraform.tfvars`:

- `addon_roles` maps an addon name to either `policy_json`, which creates a
  role with that inline policy, or `role_arn`, which binds an existing role.
  Give one of the two, not both. The role is bound with Pod Identity to the
  service account `dynamic-mcp-<addon>`, which is how the two stacks line up.
- `files_addon` does this for the files addon. Set `bucket` to use an existing
  bucket, or `create_bucket = true` to create a private bucket whose objects
  under `prefix` (default `dynamic-context/`) expire after `expire_days`
  (default 30). A bucket this stack creates also aborts incomplete multipart
  uploads after 7 days. The stack never changes the lifecycle of an existing
  bucket; set a rule there yourself. The role comes from
  [addons/files/iam-policy.json.tftpl](addons/files/iam-policy.json.tftpl).

Apply the cluster stack first. Its `files_root` output is the value for
`FILES_ROOT`, and `addon_role_arns` lists the roles it created. The shared pod
role gets no S3 permission.

## Install The Package

To build on the package in your own project, install it from a checkout of
this repository. It is not published to a package index, and the `dynamic-mcp`
name on PyPI belongs to an unrelated project.

```bash
python -m pip install ".[aws]"
```

The `[aws]` extra is required by the default `LLM_PROVIDER=bedrock`, Bedrock
embeddings, `MONGO_AUTH=aws` and a `MONGO_CREDS` secret in AWS Secrets Manager.
The `[azure]` extra is required for a `MONGO_CREDS` secret in Azure Key Vault;
install both with `python -m pip install ".[aws,azure]"` when using Key Vault
with the default Bedrock model provider. Without a secret store, IAM or Bedrock,
the base package (`python -m pip install .`) is enough. For Docker Compose, set
`CLOUD_EXTRA=azure` or `CLOUD_EXTRA=aws,azure` when building the host and setup
images.

It needs Python 3.11 or later. Import it as `dynamic_mcp`:

```python
from dynamic_mcp import DynamicMCPServer, ToolModule
```

The package version is declared once in `src/dynamic_mcp/__init__.py` and used
by the build metadata.

## Tool Modules

The host is assembled from tool modules. Each module is one group of MCP tools
mounted at `/<name>/mcp`. `MCP_MODULES` in `.env` lists the modules to mount;
the default is `query,memory,agent`.

| Module | Mounted at | Provides | Needs |
|---|---|---|---|
| `query` | `/<MCP_TOOL_NAME>/mcp` | The data domain's config-driven query tools | A tool config for `MCP_TOOL_NAME` |
| `memory` | `/memory/mcp` | The memory tools | Nothing else |
| `agent` | `/agent/mcp` | Sub-agents, the query-function builder, external-API readers | `memory` |

A host can serve one role by itself:

```bash
# The memory layer only.
MCP_MODULES=memory

# Memory and the agent tools, with no data domain.
MCP_MODULES=memory,agent

# One data domain only.
MCP_MODULES=query
MCP_TOOL_NAME=AirbnbSearch
```

On a host with no data domain, sub-agents are offered the tools of every active
domain in the config and call them over HTTP. Set `MONGO_MCP_ROOT` on that host
to the base URL that reaches the domain hosts, for example the internal load
balancer. A host with only a data domain uses the same setting to reach memory
and the other domains when it runs a strategy with
`POST /<domain>/prompt/<strategy_key>`.

### Adding a module from another package

Subclass `ToolModule` and register tools with `self.tool()`. The module's gate
only serves tools registered that way. Arguments named `token` or `agent_id`
are reserved for the server and are dropped from incoming calls. So is
`bypass`, which the host accepts and ignores on a tool call (see
[Context Patterns](docs/context-patterns.md)).

```python
from dynamic_mcp.server import ToolModule

class ClaimsModule(ToolModule):
    name = "claims"

    def register_tools(self):
        @self.tool()
        async def lookup_claim(claim_id: str) -> dict:
            """Look up one claim by id."""
            return {"claim_id": claim_id}
```

Enable it in one of two ways:

- **In code**, in your own entry point:
  `server = DynamicMCPServer(settings); server.add_module(ClaimsModule())`.
- **By name**: register the class in the `dynamic_mcp.modules` entry-point group
  of your package, then add `claims` to `MCP_MODULES`.

```toml
[project.entry-points."dynamic_mcp.modules"]
claims = "my_package.claims:ClaimsModule"
```

An installed module is never loaded unless `MCP_MODULES` names it. Override
`toolspecs()` to list a module's tools in `/claims/llm_tools` and in the
sub-agent tool catalog; until then they are reachable over MCP only.

### Adding a query handler

The data domain's tools are defined in MongoDB. Each tool config names a
handler (`"handler": "vector_search"`), and the handler is a `QueryHandler`
class. To add a new kind of config-driven tool, subclass it:

```python
from typing import Optional
from dynamic_mcp.tools import QueryHandler

class LookupHandler(QueryHandler):
    name = "lookup"                        # tool configs select it with "handler": "lookup"
    config_fields = ("key_field",)         # copied from the tool config
    required_fields = {"key_field": "the field to match on"}
    hidden_fields = ("key_field",)         # not shown to callers

    async def run(self, key: str, collection: Optional[str] = None,
                  key_field: Optional[str] = None) -> dict:
        rows = await self.mongo.agg_pipeline(collection, [{"$match": {key_field: key}}])
        return {"results": rows, "count": len(rows)}
```

The signature of `run` is the tool's input schema. `self.mongo` is the data
domain's database and `self.llm` the embedding and rerank client.

The stored tool config cannot be overridden at call time: a value the config
sets always wins over the caller's, and a parameter in `hidden_fields` is never
taken from the caller.

A `QueryStep` subclass adds a step kind for multi-step functions, selected by a
step's `"uses"` value. It implements `validate(step, label)` and
`run(step, binds)`, and lists the step fields that may hold `{{placeholders}}`
in `token_fields`.

Register both before building the app, in your own entry point:

```python
server = DynamicMCPServer(settings)
server.add_handler(LookupHandler())
server.add_step(MyStep())
app = server.build_app()
```

A name that is already registered is rejected, so built-in handlers cannot be
replaced this way. A function that uses an added step only runs on hosts that
registered that step.

## Addons

An addon is a tool module shipped as its own package. The host loads it from
the `dynamic_mcp.modules` entry-point group when `MCP_MODULES` names it, and
refuses to start if the addon does not meet the contract. To write one, see
[addons/README.md](addons/README.md).

The core image contains no addon. Each first-party addon has its own image,
built on the core image of the same release. The files addon, which stores
files in S3, lives in this repository under
[addons/files/](addons/files/README.md) and is published as the image
`ghcr.io/chapmancl/dynamic-context-files`. Images are tagged with the
addon version and `latest`. Use `latest`, or pin a version tag.

There are two ways to run an addon:

- **Its own pod.** Run the addon image with `MCP_MODULES=<addon>`. The pod
  serves only that module, at `/<addon>/mcp`, and needs no MongoDB settings.
  Set `MCP_AUTH_URL` to the memory and agent pod's `/auth/verify` so the addon
  can check tokens. On EKS, `deploy/app` does this for you; see
  [Addons on EKS](#addons-on-eks).
- **Inside a host.** Run the addon image in place of the core image and add the
  addon to `MCP_MODULES` beside the core modules, for example
  `MCP_MODULES=query,memory,agent,files`.