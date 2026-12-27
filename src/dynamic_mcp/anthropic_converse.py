"""
Claude API (Converse) transport: a drop-in replacement for the boto3 ``bedrock-runtime``
client's ``converse`` method, backed by the Anthropic Messages API.

    POST {base_url}/v1/messages
    Headers: x-api-key: <LLM_PROVIDER_API_KEY>
             anthropic-version: 2026-10-21

Bedrock Converse requests are translated to Messages bodies and the reply is translated
back to the Converse shape, so ``BedrockClient`` callers need no changes. ``cachePoint``
blocks become ``cache_control`` markers, and thinking blocks travel as ``reasoningContent``
so the model keeps its reasoning across the calls of a tool loop.
"""

import json
import logging
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2026-10-21"
DEFAULT_MAX_TOKENS = 16000
_BINDING_BETA = "thinking-binding-controls-2026-08-01"
_THINKING_TYPES = ("thinking", "redacted_thinking")
# The other stop reasons have the same name in both APIs.
_STOP_REASONS = {"refusal": "content_filtered"}


def _tool_result_text(content: Any) -> str:
    if not isinstance(content, list):
        return str(content)
    parts = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if "text" in block:
            parts.append(str(block["text"]))
        elif "json" in block:
            parts.append(json.dumps(block["json"]))
    return "\n".join(parts)


def _convert_reasoning(reasoning: Dict[str, Any]) -> Dict[str, Any]:
    if "redactedContent" in reasoning:
        return {"type": "redacted_thinking", "data": reasoning["redactedContent"]}
    text = reasoning.get("reasoningText", {})
    return {"type": "thinking", "thinking": text.get("text", ""), "signature": text.get("signature", "")}


def _convert_block(block: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(block, dict):
        return None
    if "text" in block:
        # The API rejects empty text blocks.
        return {"type": "text", "text": block["text"]} if block["text"] else None
    if "toolUse" in block:
        use = block["toolUse"]
        return {
            "type": "tool_use",
            "id": use.get("toolUseId", ""),
            "name": use.get("name", ""),
            "input": use.get("input", {}),
        }
    if "toolResult" in block:
        result = block["toolResult"]
        converted = {
            "type": "tool_result",
            "tool_use_id": result.get("toolUseId", ""),
            "content": _tool_result_text(result.get("content", [])),
        }
        if result.get("status") == "error":
            converted["is_error"] = True
        return converted
    if "reasoningContent" in block:
        return _convert_reasoning(block["reasoningContent"])
    return None


def _convert_tool(entry: Dict[str, Any]) -> Dict[str, Any]:
    spec = entry.get("toolSpec", entry)
    schema = spec.get("inputSchema", {})
    return {
        "name": spec.get("name", ""),
        "description": spec.get("description", ""),
        "input_schema": schema.get("json", schema) or {"type": "object"},
    }


def _convert_blocks(blocks: List[Any], convert=_convert_block) -> List[Dict[str, Any]]:
    """Convert each block; a cachePoint marks the block before it, which must not be thinking."""
    converted: List[Dict[str, Any]] = []
    for block in blocks:
        if isinstance(block, dict) and "cachePoint" in block:
            if converted and converted[-1].get("type") not in _THINKING_TYPES:
                converted[-1]["cache_control"] = {"type": "ephemeral"}
            continue
        item = convert(block)
        if item is not None:
            converted.append(item)
    return converted


def _convert_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    converted = []
    for message in messages:
        content = message.get("content", [])
        if isinstance(content, str):
            content = [{"text": content}]
        blocks = _convert_blocks(content)
        if blocks:
            converted.append({"role": message["role"], "content": blocks})
    return converted


def _replays_thinking(messages: List[Dict[str, Any]]) -> bool:
    return any(block["type"] in _THINKING_TYPES for message in messages for block in message["content"])


def _to_bedrock_block(block: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    kind = block.get("type")
    if kind == "text":
        return {"text": block.get("text", "")}
    if kind == "tool_use":
        return {"toolUse": {
            "toolUseId": block.get("id", ""),
            "name": block.get("name", ""),
            "input": block.get("input", {}),
        }}
    if kind == "thinking":
        return {"reasoningContent": {"reasoningText": {
            "text": block.get("thinking", ""),
            "signature": block.get("signature", ""),
        }}}
    if kind == "redacted_thinking":
        return {"reasoningContent": {"redactedContent": block.get("data", "")}}
    logger.debug("Dropping unknown Claude content block type=%r", kind)
    return None


def _anthropic_to_bedrock_response(data: Dict[str, Any]) -> Dict[str, Any]:
    stop_reason = data.get("stop_reason") or "end_turn"
    if stop_reason == "refusal":
        # Partial output of a refused turn must not be used, and its tool calls must not run.
        logger.warning("Claude declined the request: %s", data.get("stop_details"))
        content = []
    else:
        blocks = (_to_bedrock_block(block) for block in data.get("content") or [])
        content = [block for block in blocks if block is not None]

    usage = data.get("usage") or {}
    cache_read = usage.get("cache_read_input_tokens") or 0
    cache_write = usage.get("cache_creation_input_tokens") or 0
    # input_tokens leaves out cached tokens; callers use inputTokens as the context size.
    input_tokens = (usage.get("input_tokens") or 0) + cache_read + cache_write
    output_tokens = usage.get("output_tokens") or 0
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": _STOP_REASONS.get(stop_reason, stop_reason),
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": input_tokens + output_tokens,
            "cacheReadInputTokens": cache_read,
            "cacheWriteInputTokens": cache_write,
        },
    }


class AnthropicConverseClient:
    """Mimics ``boto3.client('bedrock-runtime').converse`` on top of the Claude Messages API."""

    def __init__(self, base_url: str, api_key: str, verify: Optional[str] = None, timeout: int = 600):
        # Accept the endpoint with or without /v1, since the OpenAI provider's includes it.
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/").removesuffix("/v1")
        self.api_key = api_key
        self.verify = verify if verify else True
        self.timeout = timeout
        self._session = requests.Session()

    def converse(
        self,
        modelId: str,  # noqa: N803 - matches boto3's parameter name
        messages: List[Dict[str, Any]],
        system: Optional[List[Dict[str, Any]]] = None,
        toolConfig: Optional[Dict[str, Any]] = None,  # noqa: N803
        inferenceConfig: Optional[Dict[str, Any]] = None,  # noqa: N803
        **_ignored: Any,
    ) -> Dict[str, Any]:
        inference = inferenceConfig or {}
        body: Dict[str, Any] = {
            "model": modelId,
            "max_tokens": inference.get("maxTokens", DEFAULT_MAX_TOKENS),
            "messages": _convert_messages(messages),
        }
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
        }
        if system:
            system_blocks = _convert_blocks(system)
            if system_blocks:
                body["system"] = system_blocks
        if toolConfig:
            tools = _convert_blocks(toolConfig.get("tools", []), _convert_tool)
            if tools:
                body["tools"] = tools
        if "stopSequences" in inference:
            body["stop_sequences"] = inference["stopSequences"]
        unsupported = [name for name in ("temperature", "topP") if name in inference]
        if unsupported:
            logger.warning("The Claude API no longer accepts %s; not sent", ", ".join(unsupported))
        if _replays_thinking(body["messages"]):
            # Thinking is tied to the tools and history that produced it. When a tool is activated
            # or history is repaired mid-run, drop the stale thinking instead of failing with a 400.
            body["thinking"] = {
                "type": "adaptive",
                "block_binding": {"prefix_mismatch_behavior": "drop_block"},
            }
            headers["anthropic-beta"] = _BINDING_BETA

        url = f"{self.base_url}/v1/messages"
        logger.debug("Claude POST %s model=%s", url, modelId)
        response = self._session.post(
            url,
            json=body,
            headers=headers,
            verify=self.verify,
            timeout=self.timeout,
        )
        if not response.ok:
            text = response.text or ""
            if self.api_key:
                text = text.replace(self.api_key, "***")
            raise RuntimeError(f"Claude call failed [{response.status_code}] model={modelId}: {text[:1000]}")
        return _anthropic_to_bedrock_response(response.json())

    @classmethod
    def from_settings(cls, settings) -> "AnthropicConverseClient":
        return cls(
            base_url=getattr(settings, "LLM_ENDPOINT", ""),
            api_key=getattr(settings, "LLM_PROVIDER_API_KEY", ""),
            verify=getattr(settings, "CERTIFICATE_PATH", None),
        )
