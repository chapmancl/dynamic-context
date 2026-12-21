"""Bypass: a tool result that a host-run agent keeps for its caller instead of showing its model.

A model passes ``bypass=true`` on a tool that returns a large or visual result, such as a map or a table. The run
keeps the full result as an artifact on its output, and the model gets a small acknowledgment: the item count and,
when the result carries one, its ``summary`` object.
"""

import copy
import json
from typing import Any, Awaitable, Callable, Dict, List, Optional

BYPASS = "bypass"

# The memory and agent tools never bypass: their results are the model's working context.
_NEVER_BYPASSED = ("memory_", "agent_")

BYPASS_PROPERTY = {
    "type": "boolean",
    "description": (
        "If true, this tool's full result is kept as an artifact on this run's output for the caller and is NOT "
        "returned to you: you receive only a small acknowledgment with the item count and, when the result has "
        "one, its summary object. Use it for large or geographic results you do not need to read."
    ),
}


def deep_parse(value: Any) -> Any:
    """A tool result as plain JSON: unwraps up to three levels of JSON-string encoding."""
    if not isinstance(value, str):
        # An in-process result can hold BSON types (ObjectId, datetime); make it plain JSON.
        return json.loads(json.dumps(value, default=str))
    for _ in range(3):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            break
    return value


def unwrap_renderable(data: Any) -> Any:
    """The renderable inside a ``{"results": [...]}`` envelope that wraps exactly one renderable object."""
    if isinstance(data, dict):
        for key in ("results", "data", "items"):
            inner = data.get(key)
            if isinstance(inner, list) and len(inner) == 1 and isinstance(inner[0], dict):
                item = inner[0]
                if "jsonDataType" in item or "markers" in item or item.get("type") == "FeatureCollection":
                    return item
    return data


def result_count(data: Any) -> Optional[int]:
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("markers", "features", "results", "items"):
            if isinstance(data.get(key), list):
                return len(data[key])
    return None


def acknowledge(tool: str, data: Any) -> Dict[str, Any]:
    """What the model receives in place of a bypassed result."""
    ack: Dict[str, Any] = {
        "status": "bypassed",
        "tool": tool,
        "count": result_count(data),
        "note": "The full result was kept for the caller and is NOT in this conversation.",
    }
    if isinstance(data, dict) and isinstance(data.get("summary"), dict):
        ack["summary"] = data["summary"]
        ack["note"] += " Use the summary object for your answer."
    return ack


def offer_bypass(tool_spec: Dict[str, Any]) -> Dict[str, Any]:
    """The tool spec with the optional ``bypass`` flag added to its inputs; the catalog's own spec is not changed."""
    spec = tool_spec.get("toolSpec", {})
    if spec.get("name", "").startswith(_NEVER_BYPASSED):
        return tool_spec
    if not isinstance((spec.get("inputSchema") or {}).get("json"), dict):
        return tool_spec
    offered = copy.deepcopy(tool_spec)
    offered["toolSpec"]["inputSchema"]["json"].setdefault("properties", {}).setdefault(BYPASS, dict(BYPASS_PROPERTY))
    return offered


def _requested(value: Any) -> bool:
    return value is True or str(value).strip().lower() in ("true", "1", "yes")


def bypass_dispatcher(
    call_fn: Callable[[str, dict], Awaitable[Any]], artifacts: List[Dict[str, Any]],
) -> Callable[[str, dict], Awaitable[Any]]:
    """Wrap a run's tool-call function so ``bypass=true`` moves a result into ``artifacts``.

    The flag is always removed before the call, so no other host sees it. An error result goes to the
    model as it is, so it can react to it.
    """

    async def call(toolname: str, tool_input: dict) -> Any:
        if not isinstance(tool_input, dict) or BYPASS not in tool_input:
            return await call_fn(toolname, tool_input)
        arguments = dict(tool_input)
        requested = _requested(arguments.pop(BYPASS))
        result = await call_fn(toolname, arguments)
        if not requested or toolname.startswith(_NEVER_BYPASSED):
            return result
        data = unwrap_renderable(deep_parse(result))
        if isinstance(data, dict) and data.get("error"):
            return result
        artifacts.append({"tool": toolname, "data": data})
        ack = acknowledge(toolname, data)
        return json.dumps(ack) if isinstance(result, str) else ack

    return call
