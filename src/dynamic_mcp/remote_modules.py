"""Modules served by other pods: MCP_REMOTE_MODULES, their tool lists, and where to send their calls."""

import asyncio
import copy
import logging
import os
import re
import time
from typing import Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

TOOLS_TTL_SECONDS = 300
TOOLS_TIMEOUT_SECONDS = 10
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
_URL = re.compile(r"^https?://[^\s/]+\S*$")

_cache: Dict[Tuple[str, str], Tuple[float, List[dict]]] = {}
_clock = time.monotonic


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TOOLS_TIMEOUT_SECONDS)


def clear_cache() -> None:
    _cache.clear()


def parse(text: str, root: str = "") -> Dict[str, str]:
    """MCP_REMOTE_MODULES as {name: base_url}. An entry is 'name' (served at ``root``) or 'name=base_url'."""
    root = (root or "").strip().rstrip("/")
    modules: Dict[str, str] = {}
    for raw in (text or "").split(","):
        entry = raw.strip()
        if not entry:
            continue
        name, has_url, url = entry.partition("=")
        name, url = name.strip(), url.strip().rstrip("/")
        if not _NAME.match(name):
            raise ValueError(
                f"MCP_REMOTE_MODULES entry '{entry}' is not 'name' or 'name=base_url'; "
                "a name is letters and digits starting with a letter."
            )
        if has_url:
            if not _URL.match(url):
                raise ValueError(f"MCP_REMOTE_MODULES entry '{entry}' needs an http:// or https:// base URL after '='.")
        elif root:
            url = root
        else:
            raise ValueError(f"MCP_REMOTE_MODULES names '{name}' with no base URL, and MONGO_MCP_ROOT is not set.")
        if name in modules:
            raise ValueError(f"MCP_REMOTE_MODULES names '{name}' more than once.")
        modules[name] = url
    return modules


def configured() -> Dict[str, str]:
    """The remote modules in the environment; none when MCP_REMOTE_MODULES is unset."""
    return parse(os.environ.get("MCP_REMOTE_MODULES", ""), os.environ.get("MONGO_MCP_ROOT", ""))


def base_url_for(name: str) -> Optional[str]:
    """Where a remote module is served, or None when MCP_REMOTE_MODULES does not name it."""
    try:
        return configured().get(name)
    except ValueError:
        return None


async def tools(name: str, base_url: str, jwt: str) -> List[dict]:
    """The module's toolSpecs, named '<name>_<tool>', fetched with the caller's token and cached per module."""
    key = (name, base_url)
    now = _clock()
    cached = _cache.get(key)
    if cached is not None and cached[0] > now:
        return copy.deepcopy(cached[1])
    try:
        async with _client() as client:
            reply = await client.get(f"{base_url}/{name}/llm_tools", headers={"Authorization": f"Bearer {jwt}"})
        reply.raise_for_status()
        specs = copy.deepcopy(reply.json()["tools"])
        for spec in specs:
            spec["toolSpec"]["name"] = f"{name}_{spec['toolSpec']['name']}"
    except Exception as error:
        logger.warning("Tools of remote module '%s' left out: %s: %.200s", name, type(error).__name__, error)
        return []
    _cache[key] = (now + TOOLS_TTL_SECONDS, specs)
    return copy.deepcopy(specs)


async def toolspecs(jwt: str) -> List[dict]:
    """The tools of every configured remote module that can be reached; none without MCP_REMOTE_MODULES."""
    try:
        modules = configured()
    except ValueError:
        return []
    if not modules or not jwt:
        return []
    lists = await asyncio.gather(*(tools(name, url, jwt) for name, url in modules.items()))
    return [spec for specs in lists for spec in specs]
