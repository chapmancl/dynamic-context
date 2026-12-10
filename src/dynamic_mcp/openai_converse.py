import json
import os
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import requests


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


def _bedrock_to_openai_request(
    model_id: str,
    messages: List[Dict[str, Any]],
    system: Optional[List[Dict[str, Any]]] = None,
    toolConfig: Optional[Dict[str, Any]] = None,
    inferenceConfig: Optional[Dict[str, Any]] = None,
    azure: bool = False,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"messages": []}
    if not azure:
        body["model"] = model_id

    system_text = [block["text"] for block in (system or []) if isinstance(block, dict) and "text" in block]
    if system_text:
        body["messages"].append({"role": "system", "content": "\n".join(system_text)})

    for message in messages:
        role = message.get("role")
        blocks = message.get("content", [])
        if not isinstance(blocks, list):
            blocks = [{"text": blocks}] if isinstance(blocks, str) else []
        if role == "user":
            text_parts = []
            tool_results = []
            for block in blocks:
                if not isinstance(block, dict) or "cachePoint" in block:
                    continue
                if "text" in block:
                    text_parts.append(str(block["text"]))
                elif "toolResult" in block:
                    result = block["toolResult"]
                    tool_results.append({
                        "role": "tool",
                        "tool_call_id": result.get("toolUseId", ""),
                        "content": _tool_result_text(result.get("content", [])),
                    })
            # Tool messages must directly follow the assistant message that holds the tool calls.
            body["messages"].extend(tool_results)
            if text_parts:
                body["messages"].append({"role": "user", "content": "\n".join(text_parts)})
        elif role == "assistant":
            text_parts = []
            tool_calls = []
            for block in blocks:
                if not isinstance(block, dict) or "cachePoint" in block:
                    continue
                if "text" in block:
                    text_parts.append(str(block["text"]))
                elif "toolUse" in block:
                    tool_use = block["toolUse"]
                    tool_calls.append({
                        "id": tool_use.get("toolUseId", ""),
                        "type": "function",
                        "function": {
                            "name": tool_use.get("name", ""),
                            "arguments": json.dumps(tool_use.get("input", {})),
                        },
                    })
            if text_parts or tool_calls:
                converted: Dict[str, Any] = {"role": "assistant"}
                if text_parts:
                    converted["content"] = "\n".join(text_parts)
                else:
                    converted["content"] = None
                if tool_calls:
                    converted["tool_calls"] = tool_calls
                body["messages"].append(converted)

    if toolConfig:
        tools = []
        for entry in toolConfig.get("tools", []):
            spec = entry.get("toolSpec", entry)
            tools.append({
                "type": "function",
                "function": {
                    "name": spec.get("name", ""),
                    "description": spec.get("description", ""),
                    "parameters": spec.get("inputSchema", {}).get(
                        "json", spec.get("inputSchema", {})
                    ),
                },
            })
        if tools:
            body["tools"] = tools

    inference = inferenceConfig or {}
    inference_fields = {
        "maxTokens": "max_completion_tokens",
        "temperature": "temperature",
        "topP": "top_p",
        "stopSequences": "stop",
    }
    for source, target in inference_fields.items():
        if source in inference:
            body[target] = inference[source]
    return body


def _openai_to_bedrock_response(data: Dict[str, Any]) -> Dict[str, Any]:
    choices = data.get("choices") or [{}]
    choice = choices[0]
    message = choice.get("message") or {}
    content = []
    text = message.get("content")
    if isinstance(text, str) and text:
        content.append({"text": text})
    for tool_call in message.get("tool_calls") or []:
        function = tool_call.get("function") or {}
        arguments = function.get("arguments", "")
        try:
            tool_input = json.loads(arguments) if isinstance(arguments, str) else arguments
        except (json.JSONDecodeError, TypeError):
            tool_input = {}
        content.append({
            "toolUse": {
                "toolUseId": tool_call.get("id", ""),
                "name": function.get("name", ""),
                "input": tool_input,
            }
        })

    stop_reasons = {
        "tool_calls": "tool_use",
        "stop": "end_turn",
        "length": "max_tokens",
        "content_filter": "content_filtered",
    }
    finish_reason = choice.get("finish_reason")
    usage = data.get("usage") or {}
    input_tokens = usage.get("prompt_tokens", 0)
    output_tokens = usage.get("completion_tokens", 0)
    return {
        "output": {
            "message": {
                "role": message.get("role", "assistant"),
                "content": content,
            }
        },
        "stopReason": stop_reasons.get(finish_reason, finish_reason or "end_turn"),
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": usage.get("total_tokens", input_tokens + output_tokens),
            "cacheReadInputTokens": 0,
            "cacheWriteInputTokens": 0,
        },
    }


class OpenAIConverseClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        azure: bool = False,
        api_version: Optional[str] = None,
        verify: Optional[str] = None,
        timeout: int = 120,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key
        self.azure = azure
        self.api_version = api_version or "2024-10-21"
        self.verify = verify if verify else True
        self.timeout = timeout
        self._session = requests.Session()

    @classmethod
    def from_settings(cls, settings, azure: bool = False) -> "OpenAIConverseClient":
        api_version = None
        if azure:
            api_version = (
                getattr(settings, "AZURE_OPENAI_API_VERSION", None)
                or os.getenv("AZURE_OPENAI_API_VERSION")
                or "2024-10-21"
            )
        return cls(
            base_url=getattr(settings, "LLM_ENDPOINT", ""),
            api_key=getattr(settings, "LLM_PROVIDER_API_KEY", ""),
            azure=azure,
            api_version=api_version,
            verify=getattr(settings, "CERTIFICATE_PATH", None),
        )

    def converse(
        self,
        modelId: str,
        messages: List[Dict[str, Any]],
        system: Optional[List[Dict[str, Any]]] = None,
        toolConfig: Optional[Dict[str, Any]] = None,
        inferenceConfig: Optional[Dict[str, Any]] = None,
        **ignored: Any,
    ) -> Dict[str, Any]:
        body = _bedrock_to_openai_request(
            modelId,
            messages,
            system=system,
            toolConfig=toolConfig,
            inferenceConfig=inferenceConfig,
            azure=self.azure,
        )
        headers = {"Content-Type": "application/json"}
        if self.azure:
            url = (
                f"{self.base_url}/openai/deployments/{quote(modelId, safe='')}"
                f"/chat/completions?api-version={quote(self.api_version, safe='')}"
            )
            headers["api-key"] = self.api_key
        else:
            base_url = self.base_url or "https://api.openai.com/v1"
            url = f"{base_url}/chat/completions"
            headers["Authorization"] = f"Bearer {self.api_key}"

        response = self._session.post(
            url,
            json=body,
            headers=headers,
            verify=self.verify,
            timeout=self.timeout,
        )
        if not response.ok:
            error_body = response.text.replace(self.api_key, "[REDACTED]") if self.api_key else response.text
            raise RuntimeError(f"OpenAI call failed [{response.status_code}]: {error_body[:1000]}")
        return _openai_to_bedrock_response(response.json())
