"""The addon contract: what a tool module declares, and how the host validates it at load time."""

import importlib
import os
import re
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import Any, List, Optional, Tuple

# Version of this contract, not of the package. Bump only when a declared field changes meaning.
ADDON_CONTRACT_VERSION = 1
ENTRY_POINT_GROUP = "dynamic_mcp.modules"

BUILTIN_MODULES = {
    "query": "dynamic_mcp.server.query_module:QueryModule",
    "memory": "dynamic_mcp.server.memory_module:MemoryModule",
    "agent": "dynamic_mcp.server.agent_module:AgentModule",
}

_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
CHECK_STATUSES = ("PASS", "WARN", "FAIL")


class AddonContractError(ValueError):
    """An addon, or a built-in module, does not satisfy the contract."""


@dataclass(frozen=True)
class Setting:
    """An environment variable the addon reads."""

    name: str
    description: str
    required: bool = False
    secret: bool = False


@dataclass(frozen=True)
class AddonInfo:
    """What a module declares about itself. Every module sets ``info`` as a class attribute."""

    name: str
    version: str
    contract_version: int
    summary: str
    requires: Tuple[str, ...] = ()
    settings: Tuple[Setting, ...] = ()
    scopes: Tuple[str, ...] = ()
    cloud_permissions: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CheckResult:
    """One line of ``dynamic-mcp check`` output."""

    name: str
    status: str
    detail: str = ""

    def __post_init__(self):
        if self.status not in CHECK_STATUSES:
            raise ValueError(f"status must be one of {CHECK_STATUSES}, not {self.status!r}")


@dataclass(frozen=True)
class Caller:
    """The verified identity of the agent making a call."""

    agent_key: str
    agent_name: str
    scopes: Tuple[str, ...]

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            raise PermissionError(f"the '{scope}' scope is required")


def caller(token: Any = None) -> Caller:
    """The caller behind a request. Pass a token dict or FastMCP AccessToken, or let it read the request."""
    if token is None:
        from fastmcp.server.dependencies import get_access_token

        token = get_access_token()
    if token is None:
        raise PermissionError("no caller identity")
    if isinstance(token, dict):
        key = token.get("agent_key")
        name = token.get("agent_name") or key
        scopes = token.get("scope") or []
    else:
        key = token.client_id
        name = (getattr(token, "claims", None) or {}).get("agent_name") or key
        scopes = token.scopes or []
    if not key:
        raise PermissionError("no caller identity")
    return Caller(agent_key=key, agent_name=name, scopes=tuple(scopes))


def resolve_module_class(name: str):
    """The module class enabled under ``name``: a built-in, or one entry point from an installed package."""
    target = BUILTIN_MODULES.get(name)
    if target:
        module_path, _, class_name = target.partition(":")
        return getattr(importlib.import_module(module_path), class_name)
    matches = [ep for ep in entry_points(group=ENTRY_POINT_GROUP) if ep.name == name]
    if len(matches) != 1:
        problem = "is provided by more than one installed package" if matches else "is not installed"
        raise ValueError(
            f"MCP module '{name}' {problem}. Built-in modules: {sorted(BUILTIN_MODULES)}; "
            f"other modules must register in the '{ENTRY_POINT_GROUP}' entry-point group."
        )
    return matches[0].load()


def validate_addon(module_cls: type, key: Optional[str] = None) -> AddonInfo:
    """Check a module class against the contract and return its info. Raises AddonContractError."""
    label = key or getattr(module_cls, "__name__", "module")
    info = getattr(module_cls, "info", None)
    if not isinstance(info, AddonInfo):
        raise AddonContractError(f"Module '{label}' declares no AddonInfo in its 'info' attribute.")
    if info.contract_version != ADDON_CONTRACT_VERSION:
        raise AddonContractError(
            f"Addon '{info.name}' targets addon contract {info.contract_version}; "
            f"this host runs contract {ADDON_CONTRACT_VERSION}."
        )
    if not _NAME.match(info.name):
        raise AddonContractError(f"Addon name '{info.name}' must be letters and digits, starting with a letter.")
    if key is not None and info.name != key:
        raise AddonContractError(f"MCP module '{key}' declares the name '{info.name}'.")
    for setting in info.settings:
        if setting.required and not os.getenv(setting.name):
            raise AddonContractError(f"Addon '{info.name}' needs {setting.name}: {setting.description}")
    return info


def installed_addon_infos() -> List[AddonInfo]:
    """The info of every addon installed in the entry-point group, without checking their settings."""
    infos = []
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        if ep.name in BUILTIN_MODULES:
            continue
        info = getattr(ep.load(), "info", None)
        if isinstance(info, AddonInfo):
            infos.append(info)
    return infos


def addon_env_block(infos: List[AddonInfo]) -> str:
    """The commented .env lines for the settings of each addon."""
    lines = []
    for info in infos:
        lines.append(f"# Addon {info.name} {info.version} (contract {info.contract_version}): {info.summary}")
        for setting in info.settings:
            required = "Required. " if setting.required else ""
            lines.append(f"{setting.name}=  # {required}{setting.description}")
        lines.append("")
    return "\n".join(lines)
