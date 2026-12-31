"""最小 OpenAI 兼容 JSON 客户端；无 SDK、无自动重试、响应严格限量。"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from bookkeeper.llm.config import Feature, LLMError, LLMSettings, require_llm_feature


class LLMTransportError(LLMError):
    """网络或 HTTP 失败；正文不会透传到日志。"""


class LLMResponseError(LLMError):
    """供应商响应或模型 JSON 合同无效。"""


Transport = Callable[[str, bytes, dict[str, str], float, int], bytes]


def _urllib_transport(url: str, body: bytes, headers: dict[str, str],
                      timeout: float, max_response_bytes: int) -> bytes:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read(max_response_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise LLMTransportError(f"llm_http_{exc.code}") from None
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError):
        raise LLMTransportError("llm_network_error") from None


def _reject_constant(_value: str):
    raise ValueError("non_finite_json_number")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _loads(raw: str | bytes) -> Any:
    return json.loads(raw, object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant)


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text" \
                    or not isinstance(item.get("text"), str):
                raise LLMResponseError("llm_response_content_invalid")
            parts.append(item["text"])
        return "".join(parts)
    raise LLMResponseError("llm_response_content_invalid")


class LLMClient:
    """统一文本/视觉入口；所有调用均经过功能开关和模型合同校验。"""

    def __init__(self, settings: LLMSettings, *, transport: Transport | None = None):
        self.settings = settings
        self.transport = transport or _urllib_transport

    def complete_json(self, *, feature: Feature, messages: list[dict],
                      max_output_tokens: int | None = None) -> dict:
        model = require_llm_feature(self.settings, feature)
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 1 if feature == "vision" else 0,
            "max_tokens": max_output_tokens or self.settings.request.max_output_tokens,
        }
        body = json.dumps(payload, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self.settings.api_key.get_secret_value(),
        }
        limit = self.settings.request.max_response_bytes
        raw = self.transport(
            self.settings.base_url + "/chat/completions", body, headers,
            self.settings.request.timeout_seconds, limit)
        if len(raw) > limit:
            raise LLMTransportError("llm_response_too_large")
        try:
            response = _loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise LLMResponseError("llm_response_json_invalid") from None
        try:
            content = response["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise LLMResponseError("llm_response_shape_invalid") from None
        text = _content_text(content).strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 3 and lines[0] in {"```", "```json"} \
                    and lines[-1] == "```":
                text = "\n".join(lines[1:-1]).strip()
        try:
            result = _loads(text)
        except (json.JSONDecodeError, ValueError):
            raise LLMResponseError("llm_model_output_json_invalid") from None
        if not isinstance(result, dict):
            raise LLMResponseError("llm_model_output_must_be_object")
        return result
