# dynamic-mcp-swarm

Swarm control plane addon for dynamic-context. It runs as the `swarm` module, mounted at `/swarm/mcp`.

The addon has no database access of its own. It calls the memory module over MCP with the caller's token. Lane and coordinator state lives in memory documents (`task:lane`, `task:coordinator`).

This package currently declares the contract only. Tools such as `swarm_claim` are not written yet.

Test it with `python -m unittest discover -s tests` from this folder, once `dynamic-mcp` is installed.
