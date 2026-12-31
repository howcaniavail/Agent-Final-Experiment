"""统一 YAML 配置加载；秘密值绝不进入校验错误或状态输出。"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, ValidationError, field_validator

from bookkeeper.config import PROJECT_ROOT

DEFAULT_LLM_CONFIG_PATH = PROJECT_ROOT / "local-private" / "llm.yaml"
MAX_CONFIG_BYTES = 64 * 1024
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
Feature = Literal["vision", "agent", "interaction", "report"]


class LLMError(ValueError):
    """可向 CLI 展示的稳定错误，不包含配置原文、响应正文或密钥。"""


class LLMConfigError(LLMError):
    """配置缺失或无效。"""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class LLMModels(_StrictModel):
    text: str = Field(default="", max_length=200)
    vision: str = Field(default="", max_length=200)


class LLMRequestSettings(_StrictModel):
    timeout_seconds: float = Field(default=45.0, ge=1, le=120)
    max_response_bytes: int = Field(default=1024 * 1024, ge=1024, le=4 * 1024 * 1024)
    max_output_tokens: int = Field(default=2048, ge=128, le=8192)


class LLMFeatureSettings(_StrictModel):
    vision: bool = True
    agent: bool = True
    interaction: bool = True
    report: bool = True


class LLMSettings(_StrictModel):
    """OpenAI 兼容 chat/completions 接口的统一配置。"""

    version: Literal[1] = 1
    enabled: bool = False
    provider: Literal["openai_compatible"] = "openai_compatible"
    base_url: str = Field(default="", max_length=500)
    api_key: SecretStr = SecretStr("")
    models: LLMModels = LLMModels()
    request: LLMRequestSettings = LLMRequestSettings()
    features: LLMFeatureSettings = LLMFeatureSettings()
    agent_max_steps: int = Field(default=8, ge=1, le=20)
    _api_key_source: str = PrivateAttr(default="none")
    _config_path: Path | None = PrivateAttr(default=None)

    @field_validator("base_url")
    @classmethod
    def safe_base_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise ValueError("base_url_requires_http_url")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("base_url_contains_forbidden_components")
        if parsed.scheme == "http" and parsed.hostname not in {
                "127.0.0.1", "localhost", "::1"}:
            raise ValueError("non_loopback_http_forbidden")
        if parsed.path.rstrip("/").endswith("/chat/completions"):
            raise ValueError("base_url_must_not_include_chat_completions")
        return value.rstrip("/")

    def model_for(self, feature: Feature) -> str:
        return self.models.vision if feature == "vision" else self.models.text

    def public_status(self) -> dict:
        """可安全打印的配置状态；只报告是否配置 Key，不报告 Key 本身。"""
        ready = {}
        for feature in ("vision", "agent", "interaction", "report"):
            try:
                require_llm_feature(self, feature)
            except LLMError as exc:
                ready[feature] = {"ready": False, "reason": str(exc)}
            else:
                ready[feature] = {"ready": True, "reason": "configuration_ready"}
        return {
            "status": "ok",
            "config_path": str(self._config_path) if self._config_path else None,
            "enabled": self.enabled,
            "provider": self.provider,
            "base_url": self.base_url or None,
            "models": self.models.model_dump(),
            "features": self.features.model_dump(),
            "request": self.request.model_dump(),
            "agent_max_steps": self.agent_max_steps,
            "api_key_configured": bool(self.api_key.get_secret_value()),
            "api_key_source": self._api_key_source,
            "readiness": ready,
            "online_verified": False,
        }


class _StrictLoader(yaml.SafeLoader):
    pass


def _mapping_no_duplicates(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in result:
            raise ValueError("duplicate_yaml_key")
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping_no_duplicates)


def _validation_message(exc: ValidationError) -> str:
    details = []
    for error in exc.errors():
        path = ".".join(str(part) for part in error["loc"]) or "<root>"
        details.append(f"{path}:{error['type']}")
    return "config_invalid:" + ";".join(details)


def require_llm_feature(settings: LLMSettings, feature: Feature) -> str:
    """返回该功能应使用的模型；未配置时明确失败，不做隐式网络或 mock 回退。"""
    if feature not in {"vision", "agent", "interaction", "report"}:
        raise LLMConfigError("unknown_llm_feature")
    if not settings.enabled:
        raise LLMConfigError("llm_disabled")
    if not getattr(settings.features, feature):
        raise LLMConfigError(f"llm_feature_disabled:{feature}")
    if not settings.base_url:
        raise LLMConfigError("llm_base_url_missing")
    if not settings.api_key.get_secret_value():
        raise LLMConfigError("llm_api_key_missing")
    model = settings.model_for(feature)
    if not model:
        raise LLMConfigError(f"llm_model_missing:{feature}")
    return model


def load_llm_settings(path: Path | str | None = None) -> LLMSettings:
    """加载统一 YAML；默认私有文件不存在时返回完全离线的 disabled 配置。"""
    env_path = os.environ.get("BOOKKEEPER_LLM_CONFIG")
    explicit = path is not None or bool(env_path)
    config_path = Path(path or env_path or DEFAULT_LLM_CONFIG_PATH).expanduser()
    if not config_path.exists():
        if explicit:
            raise LLMConfigError("llm_config_not_found")
        return LLMSettings()
    try:
        raw = config_path.read_bytes()
    except OSError as exc:
        raise LLMConfigError("llm_config_unreadable") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise LLMConfigError("llm_config_too_large")
    try:
        text = raw.decode("utf-8")
        data = yaml.load(text, Loader=_StrictLoader) or {}
    except (UnicodeDecodeError, yaml.YAMLError, ValueError):
        raise LLMConfigError("llm_config_yaml_invalid") from None
    if not isinstance(data, dict):
        raise LLMConfigError("llm_config_root_must_be_mapping")
    key_source = "none"
    if "api_key" in data:
        supplied = data["api_key"]
        if not isinstance(supplied, str):
            raise LLMConfigError("config_invalid:api_key:string_type")
        reference = _ENV_REFERENCE.fullmatch(supplied.strip())
        if reference:
            data["api_key"] = os.environ.get(reference.group(1), "")
            key_source = "environment"
        elif supplied:
            key_source = "file"
    try:
        settings = LLMSettings.model_validate(data)
    except ValidationError as exc:
        raise LLMConfigError(_validation_message(exc)) from None
    settings._api_key_source = key_source if settings.api_key.get_secret_value() else "none"
    settings._config_path = config_path.resolve()
    return settings
