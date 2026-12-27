# Guide For AI Agents

This guide is for an AI coding agent that helps a person configure, set up and
check a dynamic-context host. Read [README.md](README.md) for what the project
does; this file covers how to get it running with someone, safely.

The work is a short interview, then four commands:
`dynamic-mcp init`, `dynamic-mcp check`, `dynamic-mcp setup`, and
`dynamic-mcp check --host`.

## Rules

- **Never handle secret values.** Do not ask the person to paste a password,
  API key, or token into the chat, and do not open, print or summarize `.env`.
  Tell them which lines to fill in and let them edit the file themselves.
- **Never commit secrets.** `.env`, `config/` and `.tokens/` are git-ignored;
  keep them that way. Do not copy secret values into other files, logs or memory.
- **Keep tokens in files.** Run setup with `--token-file` so the agent token is
  written to a file instead of the screen, and give the host check the file
  with `--token-file`.
- **Check before and after every change.** `dynamic-mcp check` never prints a
  secret; quote its output to the person.
- **Use Docker for Python.** Every command below has a Docker Compose form.

## The Interview

Ask these in order. Each answer sets specific `.env` lines; skip questions
that an earlier answer settles.

| # | Ask | Sets |
|---|---|---|
| 1 | Where will the host run: a laptop with Docker, AWS, or Azure? | Which questions 3 and 4 apply. For AWS with SSO, the person runs `aws sso login`; compose mounts `~/.aws`. |
| 2 | What is the Atlas cluster's host name? | `MONGO_URL` = the host only, for example `cluster0.abcde.mongodb.net`. No `mongodb+srv://`, user or path. |
| 3 | How should the host sign in to MongoDB: a database user and password, or an AWS IAM role mapped to a database user? | `MONGO_AUTH=password` with `MONGO_USERNAME` and `MONGO_PASSWORD`, or `MONGO_AUTH=aws` with neither. IAM needs the `[aws]` extra and works only with AWS credentials. |
| 4 | Where are secrets kept: in `.env`, AWS Secrets Manager, or Azure Key Vault? | Nothing more for `.env`. Otherwise `MONGO_CREDS` = the secret's ARN or name (Secrets Manager, `[aws]` extra) or its URL `https://<vault>.vault.azure.net/secrets/<name>` (Key Vault, `[azure]` extra). The secret is JSON with any of `username`, `password`, `uri`, `voyageapikey`; variables in `.env` override it. |
| 5 | Which model provider and model? | `LLM_PROVIDER` = `bedrock`, `openai`, `azure_openai`, `gemini`, `anthropic` or `grove`, and `LLM_MODEL_ID` in that provider's own naming. Bedrock also needs `AWS_REGION`; the others need `LLM_ENDPOINT` and `LLM_PROVIDER_API_KEY`, except that `anthropic` (the Claude API, for example `claude-opus-5-6`) needs only the key. |
| 6 | Which embedding model? | `EMBEDDING_MODEL_ID` (default `voyage-4`) and `VOYAGE_API_KEY`. The vector indexes are 1024-dimensional, so the model must produce 1024-dimension vectors. |
| 7 | Which modules should this host serve? | `MCP_MODULES`: `query` (one data domain, named by `MCP_TOOL_NAME`), `memory`, `agent` (needs `memory`). Hosts split across machines set `MONGO_MCP_ROOT` to the address that reaches the others. `IS_LOCAL=true` offers sub-agents only this host's domain; set `false` when strategies use several domains. |
| 8 | Is a gateway in front of the host that already checks tokens? | `MCP_AUTH_ENABLED=true` (default) checks every token against `agent_identities`. Use `false` only behind such a gateway. |
| 9 | Demo data or your own? | Demo: load the Atlas sample dataset into the cluster, then use setup's `--load-tools --airbnb-vectors`. Own data: add a tool config document to `mcp_config.mcp_tools`; see [Context Patterns](docs/context-patterns.md) and the seed file `src/dynamic_mcp/setup/seeds/mcp_config.mcp_tools.json`. |
| 10 | Use the published image, or build from source? | Published (default): nothing to build; pin a release with `DYNAMIC_MCP_IMAGE=ghcr.io/chapmancl/dynamic-context:<version>`. It has both the `aws` and `azure` extras. From source (a clone, code changes, or no access to `ghcr.io`): `DYNAMIC_MCP_IMAGE=dynamic-mcp:local`, `CLOUD_EXTRA` = `aws` (default), `azure`, or `aws,azure`, and add `--build` to the first compose command. |
| 11 | Any addons? Default none. | Locally: `DYNAMIC_MCP_IMAGE` = the addon's image, for the files addon `ghcr.io/chapmancl/dynamic-context-files:latest`; `MCP_MODULES` with the addon added, for example `query,memory,agent,files`; and the addon's settings, for the files addon `FILES_ROOT=s3://<bucket>/<prefix>/`. On EKS: an entry in `addons` in `deploy/app/terraform.tfvars`, and `files_addon` (or `addon_roles`) in `deploy/cluster/terraform.tfvars` for its AWS access. See [Addons](README.md#addons) and [Addons on EKS](README.md#addons-on-eks). |

## The Commands

Run them in this order. The Docker Compose form is shown; with the package
installed, drop everything before `dynamic-mcp`. With the published image the
commands pull it; when building from source, add `--build` to the first one
and again after any code change.

```bash
# 1. Write .env from the template, then have the person fill it in.
dynamic-mcp init        # or, in a clone: cp src/dynamic_mcp/env.example .env
# Without a clone, published image only:
#   curl -fsSLO https://raw.githubusercontent.com/chapmancl/dynamic-context/master/docker-compose.yml
#   docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" -w /work ghcr.io/chapmancl/dynamic-context:latest dynamic-mcp init

# 2. Check the settings and every credential they need.
docker compose --profile setup run --rm --entrypoint dynamic-mcp setup check

# 3. Preview with the same flags, then run setup. The agent token goes to .tokens/agent.
docker compose --profile setup run --rm setup \
  --load-tools --load-memory --seed-agent --agent-name <name> --dry-run
docker compose --profile setup run --rm setup \
  --load-tools --load-memory --seed-agent --agent-name <name> --token-file /run/tokens/agent

# 4. Start the host, then check it end to end.
docker compose --profile host up -d mcp-host
docker compose --profile setup run --rm --entrypoint dynamic-mcp setup \
  check --host http://mcp-host:8000 --token-file /run/tokens/agent \
  --strategy airbnb_listing_map_output --context '{"question": "Lofts in Porto with a view"}'
```

`--strategy` is optional; it runs one stored strategy through the agent, which
calls the model.

## Reading The Check

Each line is `PASS`, `WARN` or `FAIL`, and the command exits non-zero only on
`FAIL`. The local check runs: settings, AWS credentials (only when a setting
needs them), the secret store (when `MONGO_CREDS` is set), MongoDB, the
embedding model, and one model call (`--no-model` skips it).

| Output | Cause | Fix |
|---|---|---|
| `MONGO_URL must be the cluster host only` | A connection string was pasted. | Keep only the host. |
| `LLM_PROVIDER must be one of ...` | A cloud name such as `aws` instead of a provider. | Use `bedrock` for AWS. |
| `no longer read, remove them` | Variables from an older version, for example `CLOUD_PROVIDER` or `SETTINGS_MODULE`. | Delete those lines. |
| `no AWS credentials` | No profile, SSO session or role in reach. | `aws sso login`, or check the `~/.aws` mount. |
| MongoDB authentication fails with `MONGO_AUTH=aws` | The role is not mapped to a database user, or `MONGO_CREDS` points the host at another cluster's secret. | Map the role in Atlas; remove a stale `MONGO_CREDS`. |
| `... needs dynamic-mcp[aws]` or `[azure]` | The library for a chosen setting is not installed. | Rebuild with the right `CLOUD_EXTRA`, or `pip install "dynamic-mcp[...]"`. |
| `returns N dimensions; the vector indexes use 1024` | The embedding model's vector size does not match. | Choose a 1024-dimension model. |
| Model call fails with a validation or access error | A model id from another provider's naming, or no model access in that region. | Use the provider's own model id; enable access. |
| `WARN mongodb: ... not created yet` | Setup has not run. | Run step 3. |
| `WARN mongodb: sample databases missing` | The sample dataset is not loaded. | Load it in Atlas, or ignore it for your own data. |
| `FAIL token: the host refused the token` | The token belongs to another cluster or was regenerated. | Rerun setup with `--seed-agent --token-file`. |
| `WARN data domain: ... name one with --domain` | The address answers from a pod without a data domain, as on EKS. | Add `--domain <Domain>`. |
| A strategy run passes but its answer reports a failed search | The check passes when the run completes. | Read the pod logs; a `401` from Voyage means the key did not reach the pods. |
| AWS CLI or Terraform: `permission denied` on `~/.aws/sso/cache` | A container from an older compose file rewrote the SSO cache as root. | Delete that cache file, run `aws sso login`; compose now mounts `~/.aws` read-only. |
| `docker login` to ECR fails with `The stub received bad data` | Docker Desktop's Windows credential helper, from WSL. | Log in with a temporary `DOCKER_CONFIG` folder (see the README). |
| `MCP module 'files' is not installed` | The image is the core image, which carries no addon, or the name in `MCP_MODULES` is misspelled. | Run the addon's image (`DYNAMIC_MCP_IMAGE=ghcr.io/chapmancl/dynamic-context-files:latest`) and check the name. |
| `targets addon contract N; this host runs contract M` | The addon image was built on a core image with a different addon contract. | Use the addon image and the core image from the same release, or pin both to one version. |
| An addon pod rejects every token, or its log shows an error reaching `MCP_AUTH_URL` | The pod cannot reach the memory and agent pod's `/auth/verify` through the internal load balancer. | Check that `MCP_AUTH_URL` ends in `/auth/verify`, that the memory and agent pod is running, and that the internal load balancer is up. |

## Deploying

After the Docker Compose flow works, `deploy/` puts the same image on EKS Auto
Mode. Follow [Deploy To EKS](README.md#deploy-to-eks) in the README. On EKS:

- **Image**: `image` in `deploy/app/terraform.tfvars` is the published
  `ghcr.io/chapmancl/dynamic-context:<version>`, which needs no build or push.
  Only a build from source goes through the cluster stack's ECR repository.
- **Settings** go in `env` in `deploy/app/terraform.tfvars`, with the same
  names as `.env`. That file rejects keys that look secret, because Terraform
  state stores every value.
- **Secrets** stay in `.env` (or in Secrets Manager through `MONGO_CREDS`,
  with the ARN in the cluster stack's `secret_arns`). The app stack reads only
  the secret keys from `.env` and writes them to the cluster as write-only
  values, so they never enter Terraform state. Never put a secret in a
  `.tfvars` file.
- **AWS access** comes from the pod role (`pod_role_arn`), which replaces the
  mounted `~/.aws`. With `MONGO_AUTH=aws`, ask the person to map that role in
  Atlas.
- **Network access**: the pods reach Atlas from the NAT addresses
  (`nat_public_ips`), which must be on the Atlas IP access list.
- **Addons** each run as their own pod from `addons` in
  `deploy/app/terraform.tfvars`, with no database settings and no Atlas role.
  Their AWS access comes from `files_addon` or `addon_roles` in the cluster
  stack, bound to the service account `dynamic-mcp-<addon>`. Apply the cluster
  stack first and copy its `files_root` output into the files entry's
  `FILES_ROOT`. Never put a secret in an addon's `env`.
- **Check** the result with `dynamic-mcp check --host <public_url> --domain
  <Domain>`. On EKS `/tools_config` is answered by the memory pod, so name the
  domain to check. Setup still runs from the person's machine.

Ask before `terraform apply` or `destroy`: both create or remove billed AWS
resources.
