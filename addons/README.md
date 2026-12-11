# Writing an addon

An addon is a tool module shipped as its own package. The host loads it from the `dynamic_mcp.modules` entry-point group and refuses to start if it does not satisfy the contract.

## Contract

Every module class sets an `info` attribute:

```python
from dynamic_mcp.addon import AddonInfo, Setting
from dynamic_mcp.server import ToolModule

class FilesModule(ToolModule):
    info = AddonInfo(
        name="files",
        version="0.1.0",
        contract_version=1,
        summary="Store and fetch files.",
        requires=(),
        settings=(Setting("FILES_BUCKET", "S3 bucket name.", required=True),),
        scopes=("invoke",),
    )

    def register_tools(self):
        ...
```

- `name`: letters and digits only, starting with a letter. It must match the entry-point name.
- `contract_version`: must equal `ADDON_CONTRACT_VERSION` (1).
- `requires`: other modules this one needs, for example `("memory",)`.
- `settings`: environment variables the addon reads. Required settings that are unset make the host refuse to start.

Register the class in `pyproject.toml`:

```toml
[project.entry-points."dynamic_mcp.modules"]
files = "dynamic_mcp_files.module:FilesModule"
```

## Checking an addon

Call `check_addon` from the addon's own tests:

```python
from dynamic_mcp.testing import check_addon

def test_contract():
    check_addon(FilesModule)
```

## Caller identity

Inside a tool, `caller()` returns the verified agent. Use `require(scope)` to enforce the declared scopes.

## Running `init`

`dynamic-mcp init` appends each installed addon's settings to `.env` as commented lines.
