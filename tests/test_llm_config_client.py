"""统一 LLM YAML 与 OpenAI 兼容客户端的离线合同测试。"""
import json

import pytest
from pydantic import SecretStr

from bookkeeper.llm.client import LLMClient, LLMResponseError, LLMTransportError
from bookkeeper.llm.config import (
    LLMConfigError, LLMSettings, load_llm_settings, require_llm_feature,
)


def _settings(**updates):
    values = {
        "enabled": True,
        "base_url": "https://api.example.test/v1",
        "api_key": SecretStr("synthetic-secret-key"),
        "models": {"text": "text-model", "vision": "vision-model"},
    }
    values.update(updates)
    return LLMSettings.model_validate(values)


def _config(tmp_path, text):
    path = tmp_path / "llm.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_yaml_environment_key_and_redacted_status(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_BOOKKEEPER_KEY", "environment-secret")
    path = _config(tmp_path, """
version: 1
enabled: true
base_url: https://api.example.test/v1
api_key: ${TEST_BOOKKEEPER_KEY}
models: {text: text-model, vision: vision-model}
""")
    settings = load_llm_settings(path)
    assert require_llm_feature(settings, "vision") == "vision-model"
    assert settings.api_key.get_secret_value() == "environment-secret"
    status = settings.public_status()
    assert status["api_key_source"] == "environment"
    assert status["online_verified"] is False
    assert all(item["ready"] for item in status["readiness"].values())
    serialized = json.dumps(status)
    assert "environment-secret" not in serialized
    assert "api_key\"" not in serialized


def test_yaml_direct_key_is_supported_and_redacted(tmp_path):
    secret = "file-synthetic-secret"
    settings = load_llm_settings(_config(tmp_path, f"""
enabled: true
base_url: https://api.example.test/v1
api_key: {secret}
models: {{text: text-model, vision: vision-model}}
"""))
    assert settings.api_key.get_secret_value() == secret
    assert settings.public_status()["api_key_source"] == "file"
    assert secret not in json.dumps(settings.public_status())


def test_unknown_field_validation_does_not_echo_direct_key(tmp_path):
    secret = "file-synthetic-secret"
    with pytest.raises(LLMConfigError) as caught:
        load_llm_settings(_config(tmp_path, f"""
enabled: true
base_url: https://api.example.test/v1
api_key: {secret}
models: {{text: text-model, vision: vision-model}}
unknown_field: {secret}
"""))
    assert "extra_forbidden" in str(caught.value)
    assert secret not in str(caught.value)


@pytest.mark.parametrize("body,error", [
    ("enabled: true\nenabled: false\n", "yaml_invalid"),
    ("enabled: [not-a-bool]\n", "config_invalid"),
    ("enabled: true\nbase_url: http://example.test/v1\n", "config_invalid"),
    ("enabled: true\nbase_url: https://user:pass@example.test/v1\n", "config_invalid"),
    ("enabled: true\nbase_url: https://example.test/v1/chat/completions\n", "config_invalid"),
])
def test_invalid_yaml_and_urls_fail_safely(tmp_path, body, error):
    with pytest.raises(LLMConfigError) as caught:
        load_llm_settings(_config(tmp_path, body))
    assert error in str(caught.value)
    assert "pass" not in str(caught.value)


def test_missing_explicit_file_and_disabled_incomplete_config(tmp_path):
    with pytest.raises(LLMConfigError, match="config_not_found"):
        load_llm_settings(tmp_path / "missing.yaml")
    settings = load_llm_settings(_config(tmp_path, "enabled: false\n"))
    assert settings.public_status()["api_key_configured"] is False
    with pytest.raises(LLMConfigError, match="llm_disabled"):
        require_llm_feature(settings, "agent")


def test_feature_and_model_must_be_explicitly_ready():
    settings = _settings(features={"vision": False, "agent": True,
                                   "interaction": True, "report": True})
    with pytest.raises(LLMConfigError, match="feature_disabled"):
        require_llm_feature(settings, "vision")
    with pytest.raises(LLMConfigError, match="model_missing"):
        require_llm_feature(_settings(models={"text": "", "vision": "v"}), "agent")


def test_client_uses_bearer_header_and_parses_fenced_json():
    captured = {}

    def transport(url, body, headers, timeout, limit):
        captured.update(url=url, body=json.loads(body), headers=headers,
                        timeout=timeout, limit=limit)
        return json.dumps({"choices": [{"message": {
            "content": "```json\n{\"ok\": true}\n```"}}]}).encode()

    result = LLMClient(_settings(), transport=transport).complete_json(
        feature="agent", messages=[{"role": "user", "content": "hello"}])
    assert result == {"ok": True}
    assert captured["url"] == "https://api.example.test/v1/chat/completions"
    assert captured["body"]["model"] == "text-model"
    assert captured["body"]["temperature"] == 0
    assert captured["headers"]["Authorization"] == "Bearer synthetic-secret-key"


@pytest.mark.parametrize("feature,expected", [
    ("vision", 1), ("agent", 0), ("interaction", 0), ("report", 0),
])
def test_client_temperature_by_feature(feature, expected):
    captured = {}

    def transport(url, body, headers, timeout, limit):
        captured.update(json.loads(body))
        return json.dumps({"choices": [{"message": {
            "content": "{\"ok\": true}"}}]}).encode()

    LLMClient(_settings(), transport=transport).complete_json(
        feature=feature, messages=[{"role": "user", "content": "hello"}])
    assert captured["temperature"] == expected


@pytest.mark.parametrize("raw,code", [
    (b"not-json", "response_json_invalid"),
    (b"{}", "response_shape_invalid"),
    (json.dumps({"choices": [{"message": {"content": "not-json"}}]}).encode(),
     "model_output_json_invalid"),
    (json.dumps({"choices": [{"message": {"content": "[1,2]"}}]}).encode(),
     "must_be_object"),
    (json.dumps({"choices": [{"message": {"content": "{\"x\":1,\"x\":2}"}}]}).encode(),
     "model_output_json_invalid"),
])
def test_client_rejects_invalid_response_without_leaking_secret(raw, code):
    with pytest.raises(LLMResponseError) as caught:
        LLMClient(_settings(), transport=lambda *args: raw).complete_json(
            feature="agent", messages=[])
    assert code in str(caught.value)
    assert "synthetic-secret-key" not in str(caught.value)


def test_client_enforces_response_limit():
    settings = _settings(request={"timeout_seconds": 1.0,
                                  "max_response_bytes": 1024,
                                  "max_output_tokens": 128})
    with pytest.raises(LLMTransportError, match="response_too_large"):
        LLMClient(settings, transport=lambda *args: b"x" * 1025).complete_json(
            feature="agent", messages=[])
