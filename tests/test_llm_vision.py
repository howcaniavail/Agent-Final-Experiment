"""真实视觉适配器只形成候选，并复用原有人工确认与入账门禁。"""
import json
from pathlib import Path

import pytest
from pydantic import SecretStr

from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.llm.client import LLMTransportError
from bookkeeper.llm.config import LLMSettings
from bookkeeper.llm.vision import OpenAICompatibleVisionExtractor
from bookkeeper.services.vision import BusinessReject, ingest_image, promote_visual_attempt
from bookkeeper.services.rules import load_registry

FIXTURE = Path(__file__).resolve().parents[1] / "samples" / "vision" / "fixtures" / "fixed.png"


def _settings():
    return LLMSettings.model_validate({
        "enabled": True,
        "base_url": "https://api.example.test/v1",
        "api_key": SecretStr("vision-test-secret"),
        "models": {"text": "text-model", "vision": "vision-model"},
    })


def _output(amount="12.34", confidence=0.96):
    return {
        "fields": {
            "merchant": "合成书店",
            "product": "图书",
            "paid_at": "2026-12-30T10:00:00+08:00",
            "paid_amount": amount,
            "platform_record_id": "vision-ext-1",
            "consumption_kind": "ordinary_consumption",
        },
        "field_confidence": {
            "merchant": confidence,
            "product": confidence,
            "paid_at": confidence,
            "paid_amount_minor": confidence,
            "platform_record_id": confidence,
            "consumption_kind": confidence,
        },
    }


class _Client:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.result


def _ingest(conn, tmp_path, extractor):
    return ingest_image(
        conn, EvidenceStore(tmp_path / "evidence"),
        raw_bytes=FIXTURE.read_bytes(), source_id="llm-test", platform="alipay",
        account_id="acc-1", profile="course", storage_period="2026-12",
        ext="png", parser_version=extractor.PARSER_VERSION,
        input_manifest=extractor.prepare_manifest({
            "local_candidate": {"fields": {"merchant": "mock-must-not-win"}}}),
        extractor=extractor)


def test_llm_visual_candidate_uses_model_not_local_mock_fields(conn, tmp_path):
    client = _Client(_output())
    extractor = OpenAICompatibleVisionExtractor(_settings(), client=client)
    result = _ingest(conn, tmp_path, extractor)
    assert result["status"] == "candidate"
    payload = result["attempt"]["result_payload"]
    assert payload["fields"]["merchant"] == "合成书店"
    assert payload["fields"]["paid_amount_minor"] == 1234
    assert payload["extractor_version"] == extractor.EXTRACTOR_VERSION
    assert payload["processed_input_hash"]
    assert len(client.calls) == 1
    request = client.calls[0]
    image = request["messages"][1]["content"][1]["image_url"]["url"]
    assert image.startswith("data:image/png;base64,")
    assert "vision-test-secret" not in json.dumps(request)
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0
    with pytest.raises(BusinessReject, match="confirmation_required"):
        promote_visual_attempt(
            conn, registry=load_registry(Profile.COURSE),
            attempt_id=result["attempt"]["attempt_id"],
            confirm_personal_consumption=False)


def test_llm_transport_failure_does_not_fallback_to_mock(conn, tmp_path):
    client = _Client(error=LLMTransportError("llm_network_error"))
    extractor = OpenAICompatibleVisionExtractor(_settings(), client=client)
    result = _ingest(conn, tmp_path, extractor)
    assert result["status"] == "failed"
    assert result["attempt"]["result_payload"] is None
    assert result["attempt"]["error"] == "extractor_failed:LLMTransportError"
    assert len(client.calls) == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 0


@pytest.mark.parametrize("amount", ["-1.00", "12.345", "not-a-number"])
def test_invalid_model_amount_is_controlled_candidate_failure(conn, tmp_path, amount):
    extractor = OpenAICompatibleVisionExtractor(
        _settings(), client=_Client(_output(amount=amount)))
    result = _ingest(conn, tmp_path, extractor)
    assert result["status"] == "failed"
    assert result["attempt"]["result_payload"] is None
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0


def test_missing_model_field_confidence_is_forced_to_zero(conn, tmp_path):
    output = _output(amount=None, confidence=0.99)
    output["fields"]["paid_at"] = None
    extractor = OpenAICompatibleVisionExtractor(
        _settings(), client=_Client(output))
    result = _ingest(conn, tmp_path, extractor)
    payload = result["attempt"]["result_payload"]
    assert result["attempt"]["review_status"] == "needs_supplement"
    assert payload["field_confidence"]["paid_amount_minor"] == 0
    assert payload["field_confidence"]["paid_at"] == 0
    assert "paid_amount_minor" in payload["missing_fields"]



# ---------------- M9 整改 R-04：vision ingest/retry LLM CLI 真实集成 ----------------

import hashlib
import sqlite3

from typer.testing import CliRunner

from bookkeeper.cli.main import app
from bookkeeper.llm.client import LLMClient
from bookkeeper.services.image_processing import process_payment_image


def _write_vision_cli_config(tmp_path):
    path = tmp_path / "vision-llm.yaml"
    path.write_text(
        "enabled: true\n"
        "base_url: https://api.example.test/v1\n"
        "api_key: vision-cli-synthetic-secret\n"
        "models: {text: text-model, vision: vision-model}\n",
        encoding="utf-8")
    return path


def _patch_vision_llm(monkeypatch, outcomes):
    queue = list(outcomes)
    calls = []

    def fake_complete(self, *, feature, messages, max_output_tokens=None):
        calls.append({"feature": feature, "messages": messages})
        assert feature == "vision"
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete)
    return calls


def _vision_db_counts(db):
    conn = sqlite3.connect(db)
    try:
        return (
            conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM visual_attempt").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM visual_attempt WHERE status='failed'").fetchone()[0],
        )
    finally:
        conn.close()


def _retry_cli_args(db, evidence_root, asset_id, cfg):
    return [
        "vision", "retry", asset_id, "--db", str(db),
        "--evidence-root", str(evidence_root), "--extractor", "llm",
        "--llm-config", str(cfg),
    ]


def test_vision_ingest_llm_failure_retry_material_change_and_limit(
        tmp_path, monkeypatch):
    cfg = _write_vision_cli_config(tmp_path)
    db = tmp_path / "llm-retry.db"
    evidence = tmp_path / "evidence"
    calls = _patch_vision_llm(monkeypatch, [
        LLMTransportError("llm_network_error"), _output("12.34"),
    ])
    runner = CliRunner()
    ingest = runner.invoke(app, [
        "vision", "ingest", str(FIXTURE), "--db", str(db),
        "--evidence-root", str(evidence), "--source-id", "llm-cli-fail",
        "--platform", "alipay", "--account-id", "acc", "--storage-period", "2026-12",
        "--extractor", "llm", "--llm-config", str(cfg),
    ])
    assert ingest.exit_code == 0, ingest.output
    first = json.loads(ingest.stdout)
    assert first["status"] == "failed"
    assert first["attempt"]["attempt_no"] == 1
    assert first["attempt"]["error"] == "extractor_failed:LLMTransportError"
    assert first["attempt"]["result_payload"] is None
    assert _vision_db_counts(db) == (0, 0, 1, 1)
    asset_id = first["asset_id"]

    same = runner.invoke(app, _retry_cli_args(db, evidence, asset_id, cfg))
    assert same.exit_code == 2
    assert "same_input_rejected" in json.loads(same.stdout)["error"]
    assert len(calls) == 1 and _vision_db_counts(db)[2] == 1

    manifest = tmp_path / "retry-contrast.json"
    manifest.write_text(json.dumps({"preprocess": {"contrast": 1.2}}),
                        encoding="utf-8")
    second = runner.invoke(app, [
        *_retry_cli_args(db, evidence, asset_id, cfg),
        "--input-manifest", str(manifest),
    ])
    assert second.exit_code == 0, second.output
    second_payload = json.loads(second.stdout)
    assert second_payload["status"] == "candidate"
    assert second_payload["attempt_no"] == 2
    assert second_payload["reused"] is False
    candidate = second_payload["result_payload"]
    assert candidate["fields"]["merchant"] == "合成书店"
    assert candidate["fields"]["paid_amount_minor"] == 1234
    assert candidate["extractor_version"].startswith("openai-compatible-vision-1.0:")
    assert "llm_candidate_requires_review" in candidate["warnings"]
    assert len(calls) == 2
    # 第 2 次仍只是 VisualCandidate，不自动入账。
    assert _vision_db_counts(db) == (0, 0, 2, 1)

    third_manifest = tmp_path / "retry-third.json"
    third_manifest.write_text(json.dumps({"preprocess": {"brightness": 1.1}}),
                              encoding="utf-8")
    third = runner.invoke(app, [
        *_retry_cli_args(db, evidence, asset_id, cfg),
        "--input-manifest", str(third_manifest),
    ])
    assert third.exit_code == 2
    assert "attempt_limit_reached" in json.loads(third.stdout)["error"]
    assert len(calls) == 2 and _vision_db_counts(db)[2] == 2
    assert "vision-cli-synthetic-secret" not in ingest.output + second.output + third.output


def test_vision_retry_llm_rejects_prompt_or_extractor_only_change(
        tmp_path, monkeypatch):
    cfg = _write_vision_cli_config(tmp_path)
    db = tmp_path / "mock-to-llm.db"
    evidence = tmp_path / "mock-evidence"
    calls = _patch_vision_llm(monkeypatch, [_output("12.34")])
    runner = CliRunner()
    ingest = runner.invoke(app, [
        "vision", "ingest", str(FIXTURE), "--db", str(db),
        "--evidence-root", str(evidence), "--source-id", "mock-then-llm",
        "--platform", "alipay", "--account-id", "acc", "--storage-period", "2026-12",
        "--extractor", "mock",
    ])
    assert ingest.exit_code == 0, ingest.output
    asset_id = json.loads(ingest.stdout)["asset_id"]

    switched = runner.invoke(app, _retry_cli_args(db, evidence, asset_id, cfg))
    assert switched.exit_code == 2
    assert "material_input_unchanged" in json.loads(switched.stdout)["error"]
    assert calls == []

    prompt_file = tmp_path / "prompt-only.json"
    prompt_file.write_text(json.dumps({"prompt_version": "brand-new-prompt"}),
                           encoding="utf-8")
    prompt_only = runner.invoke(app, [
        *_retry_cli_args(db, evidence, asset_id, cfg),
        "--input-manifest", str(prompt_file),
    ])
    assert prompt_only.exit_code == 2
    assert "material_input_unchanged" in json.loads(prompt_only.stdout)["error"]
    assert calls == []

    # 内联 JSON 被当成文件路径读取，安全失败且不调模型。
    inline = runner.invoke(app, [
        *_retry_cli_args(db, evidence, asset_id, cfg),
        "--input-manifest", '{"preprocess":{"contrast":1.2}}',
    ])
    assert inline.exit_code == 2 and calls == []

    changed = tmp_path / "real-preprocess.json"
    changed.write_text(json.dumps({"preprocess": {"contrast": 1.2}}),
                       encoding="utf-8")
    ok = runner.invoke(app, [
        *_retry_cli_args(db, evidence, asset_id, cfg),
        "--input-manifest", str(changed),
    ])
    assert ok.exit_code == 0, ok.output
    result = json.loads(ok.stdout)
    assert result["status"] == "candidate" and result["attempt_no"] == 2
    payload = result["result_payload"]
    settings = __import__(
        "bookkeeper.llm.config", fromlist=["load_llm_settings"]).load_llm_settings(cfg)
    expected_extractor = OpenAICompatibleVisionExtractor(settings)
    assert payload["extractor_version"] == expected_extractor.EXTRACTOR_VERSION
    expected_hash = process_payment_image(
        FIXTURE.read_bytes(), {"preprocess": {"contrast": 1.2}}).processed_input_hash
    assert payload["processed_input_hash"] == expected_hash
    assert payload["transform"]["preprocess"]["contrast"] == 1.2
    assert len(calls) == 1 and _vision_db_counts(db)[:2] == (0, 0)


def test_vision_retry_help_documents_material_gate_and_json_path():
    completed = CliRunner().invoke(app, ["vision", "retry", "--help"])
    assert completed.exit_code == 0
    for phrase in ("same_input_rejected", "material_input_unchanged",
                   "attempt_limit_reached", "prompt_version",
                   "JSON 文件路径"):
        assert phrase in completed.output



def test_documented_retry_manifest_and_cli_commands_run_verbatim(
        tmp_path, monkeypatch):
    import re
    import shlex

    root = Path(__file__).resolve().parents[1]
    runner = CliRunner()
    # 每个文档用独立资产执行，避免两份文档示例共享同一 asset 消耗次数。
    # 公开白名单不含开发过程文档，因此公开包至少验证 README，开发工作树再附加验证过程文档。
    docs = ["README.md"]
    if (root / "开发文档/M9-大模型接入.md").is_file():
        docs.append("开发文档/M9-大模型接入.md")
    for index, relative_doc in enumerate(docs):
        text = (root / relative_doc).read_text(encoding="utf-8")
        json_blocks = re.findall(r"```json\n(.*?)```", text, flags=re.S)
        manifest_block = next(
            b for b in json_blocks if '"contrast": 1.2' in b)
        manifest_data = json.loads(manifest_block)
        assert manifest_data == {"preprocess": {"contrast": 1.2}}

        bash_blocks = re.findall(r"```bash\n(.*?)```", text, flags=re.S)
        script = next(b for b in bash_blocks if "vision retry ASSET_ID" in b)
        tokens = shlex.split(script.replace("\\\n", " "))
        module_flag = tokens.index("-m")
        assert tokens[module_flag + 1] == "bookkeeper.cli.main"
        cli_args = tokens[module_flag + 2:]

        cfg = tmp_path / f"doc-{index}-llm.yaml"
        cfg.write_text(
            "enabled: true\nbase_url: https://api.example.test/v1\n"
            "api_key: doc-retry-key\n"
            "models: {text: text-model, vision: vision-model}\n",
            encoding="utf-8")
        calls = _patch_vision_llm(monkeypatch, [_output("12.34")])
        db = tmp_path / f"doc-{index}-vision.db"
        evidence = tmp_path / f"doc-{index}-evidence"
        ingest = runner.invoke(app, [
            "vision", "ingest", str(FIXTURE), "--db", str(db),
            "--evidence-root", str(evidence), "--source-id", f"doc-{index}",
            "--platform", "alipay", "--account-id", "acc",
            "--storage-period", "2026-12", "--extractor", "mock",
        ])
        assert ingest.exit_code == 0, ingest.output
        asset_id = json.loads(ingest.stdout)["asset_id"]
        manifest_path = tmp_path / f"doc-{index}-manifest.json"
        manifest_path.write_text(manifest_block, encoding="utf-8")

        replacements = {
            "ASSET_ID": asset_id,
            "vision.db": str(db),
            "vision-evidence": str(evidence),
            "llm.yaml": str(cfg),
            "retry-manifest.json": str(manifest_path),
        }
        resolved_args = [replacements.get(token, token) for token in cli_args]
        completed = runner.invoke(app, resolved_args)
        assert completed.exit_code == 0, completed.output
        result = json.loads(completed.stdout)
        assert result["status"] == "candidate" and result["attempt_no"] == 2
        assert result["result_payload"]["transform"]["preprocess"]["contrast"] == 1.2
        assert len(calls) == 1 and _vision_db_counts(db)[:2] == (0, 0)
