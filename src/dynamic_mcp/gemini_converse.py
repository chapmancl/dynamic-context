"""
Gemini (Converse) transport: a drop-in replacement for the boto3 ``bedrock-runtime``
client's ``converse`` method, backed by the Gemini generateContent REST API.

    POST {base_url}/models/{modelId}:generateContent
    Header: x-goog-api-key: <LLM_PROVIDER_API_KEY>

Bedrock Converse requests are translated to generateContent bodies and the reply is
translated back to the Converse shape, so ``BedrockClient`` callers need no changes.
"""

import json
import logging
import uuid
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_UNSUPPORTED_SCHEMA_KEYS = ("additionalProperties", "$schema", "default")
_STOP_REASONS = {"STOP": "end_turn", "MAX_TOKENS": "max_tokens"}


def _clean_schema(schema: Any) -> Any:
    """Drop the JSON Schema keys Gemini's OpenAPI subset rejects, at every depth."""
    if isinstance(schema, dict):
        return {k: _clean_schema(v) for k, v in schema.items() if k not in _UNSUPPORTED_SCHEMA_KEYS}
    if isinstance(schema, list):
        return [_clean_schema(item) for item in schema]
    return schema


def _convert_tools(tool_config: Dict[str, Any]) -> List[Dict[str, Any]]:
    declarations = []
    for entry in tool_config.get("tools", []):
        spec = entry.get("toolSpec", entry)
        declaration = {"name": spec.get("name", ""), "description": spec.get("description", "")}
        schema = spec.get("inputSchema", {})
        schema = _clean_schema(schema.get("json", schema))
        if schema.get("properties"):
            declaration["parameters"] = schema
        declarations.append(declaration)
    return [{"functionDeclarations": declarations}] if declarations else []


def _tool_names(messages: List[Dict[str, Any]]) -> Dict[str, str]:
    names = {}
    for message in messages:
        for block in message.get("content", []):
            if isinstance(block, dict) and "toolUse" in block:
                use = block["toolUse"]
                names[use.get("toolUseId", "")] = use.get("name", "")
    return names


def _tool_result_content(blocks: List[Dict[str, Any]]) -> Any:
    texts = [b["text"] for b in blocks if isinstance(b, dict) and "text" in b]
    if texts:
        return "\n".join(texts)
    for block in blocks:
        if isinstance(block, dict) and "json" in block:
            return block["json"]
    return ""


def _convert_part(block: Any, names: Dict[str, str]) -> Optional[Dict[str, Any]]:
    if not isinstance(block, dict):
        return None
    if "text" in block:
        return {"text": block["text"]}
    if "toolUse" in block:
        use = block["toolUse"]
        return {"functionCall": {"name": use.get("name", ""), "args": use.get("input", {})}}
    if "toolResult" in block:
        result = block["toolResult"]
        tool_use_id = result.get("toolUseId", "")
        return {"functionResponse": {
            "name": names.get(tool_use_id, tool_use_id),
            "response": {"content": _tool_result_content(result.get("content", []))},
        }}
    return None


def _convert_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    names = _tool_names(messages)
    contents = []
    for message in messages:
        content = message.get("content", [])
        if isinstance(content, str):
            content = [{"text": content}]
        parts = [p for p in (_convert_part(block, names) for block in content) if p is not None]
        contents.append({"role": "model" if message["role"] == "assistant" else "user", "parts": parts})
    return contents


def _convert_system(system: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"parts": [{"text": b["text"]} for b in system if isinstance(b, dict) and "text" in b]}


def _generation_config(inference: Dict[str, Any]) -> Dict[str, Any]:
    names = {"maxTokens": "maxOutputTokens", "temperature": "temperature", "topP": "topP", "stopSequences": "stopSequences"}
    return {gemini: inference[bedrock] for bedrock, gemini in names.items() if bedrock in inference}


def _gemini_to_bedrock_response(data: Dict[str, Any]) -> Dict[str, Any]:
    candidate = data["candidates"][0]
    content = []
    for part in candidate.get("content", {}).get("parts", []):
        if "text" in part:
            content.append({"text": part["text"]})
        elif "functionCall" in part:
            call = part["functionCall"]
            content.append({"toolUse": {
                "toolUseId": call.get("id") or uuid.uuid4().hex,
                "name": call.get("name", ""),
                "input": call.get("args", {}),
            }})
    if any("toolUse" in block for block in content):
        stop_reason = "tool_use"
    else:
        stop_reason = _STOP_REASONS.get(candidate.get("finishReason", "STOP"), "content_filtered")

    usage = data.get("usageMetadata", {})
    input_tokens = usage.get("promptTokenCount", 0)
    output_tokens = usage.get("candidatesTokenCount", 0)
    return {
        "output": {"message": {"role": "assistant", "content": content}},
        "stopReason": stop_reason,
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": usage.get("totalTokenCount", input_tokens + output_tokens),
            "cacheReadInputTokens": 0,
            "cacheWriteInputTokens": 0,
        },
    }


class GeminiConverseClient:
    """Mimics ``boto3.client('bedrock-runtime').converse`` on top of Gemini generateContent."""

    def __init__(self, base_url: str, api_key: str, verify: Optional[str] = None, timeout: int = 120):
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key
        self.verify = verify if verify else True
        self.timeout = timeout
        self._session = requests.Session()

    def _failure(self, summary: str, text: str) -> RuntimeError:
        body = (text or "").replace(self.api_key, "***") if self.api_key else (text or "")
        return RuntimeError(f"{summary}: {body[:1000]}")

    def converse(
        self,
        modelId: str,  # noqa: N803 - matches boto3's parameter name
        messages: List[Dict[str, Any]],
        system: Optional[List[Dict[str, Any]]] = None,
        toolConfig: Optional[Dict[str, Any]] = None,  # noqa: N803
        inferenceConfig: Optional[Dict[str, Any]] = None,  # noqa: N803
        **_ignored: Any,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"contents": _convert_messages(messages)}
        if system:
            body["systemInstruction"] = _convert_system(system)
        if toolConfig:
            tools = _convert_tools(toolConfig)
            if tools:
                body["tools"] = tools
        generation = _generation_config(inferenceConfig or {})
        if generation:
            body["generationConfig"] = generation

        url = f"{self.base_url}/models/{modelId}:generateContent"
        logger.debug("Gemini POST %s", url)
        response = self._session.post(
            url,
            json=body,
            headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key},
            verify=self.verify,
            timeout=self.timeout,
        )
        if not response.ok:
            raise self._failure(f"Gemini call failed [{response.status_code}] model={modelId}", response.text)
        data = response.json()
        if not data.get("candidates"):
            raise self._failure(f"Gemini returned no candidates model={modelId}", response.text or json.dumps(data))
        return _gemini_to_bedrock_response(data)

    @classmethod
    def from_settings(cls, settings) -> "GeminiConverseClient":
        return cls(
            base_url=getattr(settings, "LLM_ENDPOINT", "") or DEFAULT_BASE_URL,
            api_key=getattr(settings, "LLM_PROVIDER_API_KEY", ""),
            verify=getattr(settings, "CERTIFICATE_PATH", None),
        )
