# dynamic-context files addon

S3 file tools for the dynamic-context host. Each caller reads and writes only its own workspace and session folders. The addon's pod has no MongoDB connection; it checks tokens through the memory pod (`MCP_AUTH_URL`).

## Settings

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `FILES_ROOT` | yes | none | `s3://<bucket>[/<prefix>]`. Everything the addon writes lives under this root. |
| `FILES_EXPIRE_DAYS` | no | 30 | Days before a file expires. The bucket lifecycle rule must match; `check` warns when it does not. |
| `FILES_MAX_READ_BYTES` | no | 262144 | Most text one read returns. Longer reads are cut and marked `truncated`. |
| `FILES_MAX_EDIT_BYTES` | no | 5242880 | Largest object a write, edit, copy or line read handles. |

The addon needs these S3 permissions: `s3:ListBucket`, `s3:GetObject`, `s3:PutObject`, `s3:DeleteObject` and `s3:GetLifecycleConfiguration`. `s3:ListBucket` may be limited to the root prefix with an `s3:prefix` condition, as in the template. See [iam-policy.json.tftpl](iam-policy.json.tftpl) for the policy template.

## Tools

Every tool takes `space` (`workspace` or `session`) and `name`, and is served at `/files/mcp`. Sub-agents see them as `files_<tool>`.

- `list_files(space, name, prefix, limit, continuation)`
- `file_info(space, name, path)`
- `read_file(space, name, path, start_line, end_line, offset, length, encoding)`
- `write_file(space, name, path, content, encoding, if_match, overwrite)`
- `edit_file(space, name, path, old_text, new_text, if_match)`
- `copy_file(space, name, src, dst, dst_space, dst_name, overwrite)`
- `delete_file(space, name, path, if_match)`

Read tools need the `read` scope; write tools need `write`. The scope is checked before any S3 call.

## Layout and ownership

Files live at `<root>/workspaces/<owner>/<name>/<path>` or `<root>/sessions/<owner>/<name>/<path>`. The owner is the caller's verified agent name, quoted for S3. It never comes from a tool argument, so one caller cannot reach another caller's folders. Paths may use letters, digits, `.`, `_`, `-` and `/`, with no `..`, empty or absolute segments, and at most 512 characters.

Names and session ids use the same rule: 1 to 64 letters, digits, `.`, `_` or `-`. A session id such as `2026-12-11T17:00` is refused because `:` is not allowed; use `2026-12-11T17-00` instead.

## Conflicts

Writes are conditional. A write to an existing file needs `if_match` (the ETag from an earlier read) or `overwrite=true`. A stale ETag, or an unexpected existing file, returns `{"error": "conflict", "current_etag": ...}` and changes nothing. `edit_file` requires `old_text` to match exactly once.

## Lifecycle

Files expire after `FILES_EXPIRE_DAYS` (30 by default). Expiry is an S3 lifecycle rule on the bucket, set by the operator; the addon does not delete files on its own. `dynamic-mcp check` reports a warning when no enabled rule covers `FILES_ROOT` within that number of days.

## Image

The addon image is `ghcr.io/<owner>/dynamic-context-files`, tagged with the addon version and `latest`, built for `linux/amd64` and `linux/arm64` on top of the core image of the same release. Build it locally with:

```bash
docker build --build-arg BASE_IMAGE=dynamic-context:local --target addon -t dynamic-context-files:local addons/files
```

## Run modes

- **Own pod**: run the files module alone with `MCP_MODULES=files` on the addon image. Its tools are served at `/files/mcp`.
- **Inside the host**: run `MCP_MODULES=query,memory,agent,files` on the addon image, so one host serves the files tools beside the others.

Both modes need `MCP_AUTH_URL` pointing at the memory pod's `/auth/verify`.

## Tests

```bash
docker build -q --provenance=false --build-arg BASE_IMAGE=dynamic-context:local --target tests -t dynamic-context-files:test addons/files
docker run --rm dynamic-context-files:test
```

## Layout

- `src/dynamic_mcp_files/__init__.py`: `FilesModule`, the tools and their Bedrock specs
- `src/dynamic_mcp_files/tools.py`: the file operations, settings and `check_files`
- `src/dynamic_mcp_files/store.py`: the `FileStore` protocol and the S3 store
- `src/dynamic_mcp_files/paths.py`: name, path and key rules
- `tests/`: unit tests with an in-memory store and botocore Stubber
