"""CLI 统一配置入口的离线子进程探针。"""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def _run(*args, env=None):
    process_env = os.environ.copy()
    process_env["PYTHONPATH"] = str(ROOT / "src")
    if env:
        process_env.update(env)
    return subprocess.run(
        [sys.executable, "-m", "bookkeeper.cli.main", *args], cwd=ROOT,
        env=process_env, text=True, capture_output=True, timeout=30)


def test_llm_preflight_is_offline_and_does_not_print_key(tmp_path):
    config = tmp_path / "llm.yaml"
    config.write_text("""enabled: true
base_url: https://api.example.test/v1
api_key: ${CLI_LLM_TEST_KEY}
models: {text: text-model, vision: vision-model}
""", encoding="utf-8")
    completed = _run("llm", "preflight", "--config", str(config),
                     env={"CLI_LLM_TEST_KEY": "cli-synthetic-secret"})
    assert completed.returncode == 0, completed.stdout + completed.stderr
    payload = json.loads(completed.stdout)
    assert payload["online_verified"] is False
    assert payload["api_key_configured"] is True
    assert "cli-synthetic-secret" not in completed.stdout + completed.stderr


def test_explicit_llm_vision_with_disabled_config_fails_before_image_ingest(tmp_path):
    config = tmp_path / "disabled.yaml"
    config.write_text("enabled: false\n", encoding="utf-8")
    db = tmp_path / "vision.db"
    completed = _run(
        "vision", "ingest", str(ROOT / "samples" / "vision" / "fixtures" / "fixed.png"),
        "--db", str(db), "--evidence-root", str(tmp_path / "evidence"),
        "--source-id", "test", "--platform", "alipay", "--account-id", "acc",
        "--storage-period", "2026-12", "--extractor", "llm",
        "--llm-config", str(config))
    assert completed.returncode == 2
    assert "llm_disabled" in completed.stdout
    assert not (tmp_path / "evidence").exists()



# ---------------- M9 整改：agent ask 与只读 explain CLI 端到端 ----------------

import hashlib
import re
import sqlite3
import pytest
from conftest import inject as _inject
from test_m5_reports import _pay as _m5_pay, _reports as _m5_reports
from typer.testing import CliRunner

from bookkeeper.cli.main import app
from bookkeeper.config import Profile
from bookkeeper.llm.client import LLMClient, LLMTransportError
from bookkeeper.services.batch import run_batch
from bookkeeper.services.interaction import build_interaction_pack
from bookkeeper.services.reports import build_annual_report, build_monthly_report
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate

AGENT_CLI_KEY = "agent-cli-synthetic-secret-key"


def _write_agent_config(tmp_path, *, enabled=True, extra=""):
    cfg = tmp_path / f"agent-llm-{enabled}.yaml"
    cfg.write_text(
        f"enabled: {str(enabled).lower()}\n"
        "base_url: https://api.example.test/v1\n"
        f"api_key: {AGENT_CLI_KEY}\n"
        "models: {text: text-model, vision: vision-model}\n" + extra,
        encoding="utf-8")
    return cfg


def _patch_llm(monkeypatch, responses):
    queue = list(responses)
    calls = []

    def fake_complete(self, *, feature, messages, max_output_tokens=None):
        calls.append({"feature": feature, "messages": messages})
        assert queue, "测试未预期的额外模型调用"
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete)
    return calls


def _extract_json_output(text):
    matches = list(re.finditer(r"\{\n  \"", text))
    for match in reversed(matches):
        try:
            return json.loads(text[match.start():])
        except json.JSONDecodeError:
            continue
    for line in text.splitlines():
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    raise AssertionError(f"输出中未找到 JSON：{text}")


def _init_empty_db(path):
    conn = connect(path)
    migrate(conn)
    conn.close()


def test_agent_ask_cli_default_read_tool_then_final(tmp_path, monkeypatch):
    db = tmp_path / "agent-read.db"
    _init_empty_db(db)
    cfg = _write_agent_config(tmp_path)
    calls = _patch_llm(monkeypatch, [
        {"action": "tool", "tool": "coverage_status", "args": {}},
        {"action": "final", "message": "当前没有登记覆盖缺口。"},
    ])
    completed = CliRunner().invoke(app, [
        "agent", "ask", "检查覆盖状态", "--db", str(db), "--llm-config", str(cfg),
    ])
    assert completed.exit_code == 0, completed.output
    payload = _extract_json_output(completed.stdout)
    assert payload["status"] == "completed"
    assert payload["trace"][0]["tool"] == "coverage_status"
    assert len(calls) == 2 and all(c["feature"] == "agent" for c in calls)
    assert AGENT_CLI_KEY not in completed.output + str(completed.stderr_bytes)


@pytest.mark.parametrize("user_input,expected_status,should_run", [
    ("n\n", "aborted_write_denied", False),
    ("y\n", "completed", True),
    ("", "aborted_write_denied", False),
])
def test_agent_ask_cli_allow_write_terminal_confirmation(
        tmp_path, monkeypatch, user_input, expected_status, should_run):
    db = tmp_path / f"agent-write-{len(user_input)}-{should_run}.db"
    _init_empty_db(db)
    cfg = _write_agent_config(tmp_path)
    _patch_llm(monkeypatch, [
        {"action": "tool", "tool": "batch_run_or_resume",
         "args": {"batch_key": "agent-cli-write-batch"}},
        {"action": "final", "message": "批次已执行。"},
    ])
    completed = CliRunner().invoke(app, [
        "agent", "ask", "运行批次", "--allow-write", "--db", str(db),
        "--llm-config", str(cfg),
    ], input=user_input)
    assert completed.exit_code == 0, completed.output
    assert "可能推进批次" in completed.output
    payload = _extract_json_output(completed.stdout)
    assert payload["status"] == expected_status
    check = sqlite3.connect(db)
    try:
        batch_count = check.execute(
            "SELECT COUNT(*) FROM batch WHERE batch_key='agent-cli-write-batch'"
        ).fetchone()[0]
        tool_audits = check.execute(
            "SELECT COUNT(*) FROM audit_record WHERE action='agent_tool'"
            " AND result='batch_run_or_resume:ok'").fetchone()[0]
    finally:
        check.close()
    assert batch_count == (1 if should_run else 0)
    assert tool_audits == (1 if should_run else 0)


def test_agent_ask_cli_pack_deliver_confirmation_shows_delivery_risk(
        tmp_path, monkeypatch):
    db = tmp_path / "agent-pack.db"
    setup = connect(db)
    migrate(setup)
    run_batch(setup, "existing-pack", load_registry(Profile.COURSE))
    setup.close()
    cfg = _write_agent_config(tmp_path)
    _patch_llm(monkeypatch, [
        {"action": "tool", "tool": "pack_deliver",
         "args": {"batch_key": "existing-pack"}},
        {"action": "final", "message": "互动包已投递。"},
    ])
    completed = CliRunner().invoke(app, [
        "agent", "ask", "投递互动包", "--allow-write", "--db", str(db),
        "--llm-config", str(cfg),
    ], input="y\n")
    assert completed.exit_code == 0, completed.output
    assert "会投递互动包" in completed.output and "投递状态" in completed.output
    payload = _extract_json_output(completed.stdout)
    assert payload["status"] == "completed"
    assert payload["trace"][0]["tool"] == "pack_deliver"


def test_agent_ask_cli_never_executes_feedback_submit(tmp_path, monkeypatch):
    db = tmp_path / "agent-no-feedback.db"
    _init_empty_db(db)
    cfg = _write_agent_config(tmp_path)
    _patch_llm(monkeypatch, [{
        "action": "tool", "tool": "feedback_submit",
        "args": {"batch_key": "none", "feedback_batch_id": "fb-forged",
                 "answers": []},
    }])
    completed = CliRunner().invoke(app, [
        "agent", "ask", "帮我提交反馈", "--allow-write", "--db", str(db),
        "--llm-config", str(cfg),
    ], input="y\n")
    assert completed.exit_code == 0, completed.output
    payload = _extract_json_output(completed.stdout)
    assert payload["status"] == "aborted_invalid_action"
    assert "确认执行这一次写工具调用" not in completed.output
    check = sqlite3.connect(db)
    assert check.execute("SELECT COUNT(*) FROM audit_record").fetchone()[0] == 0
    check.close()


@pytest.mark.parametrize("case", ["bad_tool", "bad_args", "max_steps", "llm_error"])
def test_agent_ask_cli_safe_terminations_do_not_leak_key(
        tmp_path, monkeypatch, case):
    db = tmp_path / f"agent-safe-{case}.db"
    _init_empty_db(db)
    cfg = _write_agent_config(
        tmp_path, extra=("agent_max_steps: 1\n" if case == "max_steps" else ""))
    responses = {
        "bad_tool": [{"action": "tool", "tool": "shell_exec", "args": {}}],
        "bad_args": [{"action": "tool", "tool": "batch_run_or_resume",
                      "args": {"batch_key": ["not-str"]}}],
        "max_steps": [
            {"action": "tool", "tool": "coverage_status", "args": {}},
            {"action": "tool", "tool": "coverage_status", "args": {}},
        ],
        "llm_error": [LLMTransportError("llm_http_503")],
    }[case]
    _patch_llm(monkeypatch, responses)
    extra_args = ["--allow-write"] if case == "bad_args" else []
    completed = CliRunner().invoke(app, [
        "agent", "ask", "测试安全终止", *extra_args, "--db", str(db),
        "--llm-config", str(cfg),
    ], input="y\n")
    expected_exit = 2 if case == "llm_error" else 0
    assert completed.exit_code == expected_exit, completed.output
    payload = _extract_json_output(completed.stdout)
    expected = {"bad_tool": "aborted_invalid_action",
                "bad_args": "aborted_invalid_action",
                "max_steps": "aborted_max_steps",
                "llm_error": None}[case]
    if expected is not None:
        assert payload["status"] == expected
    else:
        assert payload["error"] == "llm_http_503"
    assert AGENT_CLI_KEY not in completed.output + completed.stderr
    assert "Traceback" not in completed.output + completed.stderr
    if case == "bad_args":
        assert "确认执行这一次写工具调用" not in completed.output
    check = sqlite3.connect(db)
    assert check.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='agent_tool'"
        " AND result LIKE 'batch_run_or_resume:%'").fetchone()[0] == 0
    check.close()


@pytest.mark.parametrize("config_kind,expected_error", [
    ("disabled", "llm_disabled"),
    ("missing", "llm_config_not_found"),
])
def test_agent_ask_cli_config_preflight_does_not_create_or_migrate_db(
        tmp_path, config_kind, expected_error):
    if config_kind == "disabled":
        cfg = _write_agent_config(tmp_path, enabled=False)
    else:
        cfg = tmp_path / "missing-explicit.yaml"
    db = tmp_path / "must-not-exist.db"
    completed = CliRunner().invoke(app, [
        "agent", "ask", "查询", "--db", str(db), "--llm-config", str(cfg),
    ])
    assert completed.exit_code == 2
    payload = _extract_json_output(completed.stdout)
    assert expected_error in payload["error"]
    assert not db.exists()


def _setup_explain_db(db_path):
    conn = connect(db_path)
    migrate(conn)
    registry = load_registry(Profile.COURSE)
    _inject(conn, record_type="payment", record_id="explain-tx", normalized={
        "merchant": "解释测试商户", "paid_at": "2026-12-20T10:00:00+08:00",
        "paid_amount_minor": 4567, "consumption_kind": "ordinary_consumption",
    })
    run_batch(conn, "batch-explain", registry)
    pack = build_interaction_pack(conn, batch_key="batch-explain",
                                  registry=registry)
    conn.close()
    return pack


def _issue_db_facts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        issues = conn.execute(
            "SELECT issue_id,status,no_progress_count,attempt_count,version"
            " FROM issue ORDER BY issue_id").fetchall()
        audits = conn.execute("SELECT COUNT(*) FROM audit_record").fetchone()[0]
        return issues, audits
    finally:
        conn.close()


def test_issues_explain_cli_happy_path_and_strict_readonly(tmp_path, monkeypatch):
    db = tmp_path / "issues-explain.db"
    pack = _setup_explain_db(db)
    cfg = _write_agent_config(tmp_path)
    ids = [item["issue_id"] for section in pack["sections"].values()
           for item in section]
    narrative_items = [{"id": iid, "text": "请确认该问题。"}
                       for iid in reversed(ids)]
    calls = _patch_llm(monkeypatch, [{
        "title": "本期待确认", "summary": "有一项待确认。",
        "items": narrative_items,
    }])
    before = _issue_db_facts(db)
    completed = CliRunner().invoke(app, [
        "issues", "explain", "--batch-key", "batch-explain", "--db", str(db),
        "--llm-config", str(cfg),
    ])
    assert completed.exit_code == 0, completed.output
    payload = _extract_json_output(completed.stdout)
    assert payload["batch_key"] == "batch-explain"
    assert payload["source_pack_hash"] == pack["pack_hash"]
    assert sorted(item["id"] for item in payload["items"]) == sorted(ids)
    assert len(calls) == 1
    assert _issue_db_facts(db) == before
    assert AGENT_CLI_KEY not in completed.output


@pytest.mark.parametrize("mode", ["omit", "add"])
def test_issues_explain_cli_rejects_model_issue_id_changes_safely(
        tmp_path, monkeypatch, mode):
    db = tmp_path / f"issues-explain-{mode}.db"
    pack = _setup_explain_db(db)
    cfg = _write_agent_config(tmp_path)
    ids = [item["issue_id"] for section in pack["sections"].values()
           for item in section]
    items = [{"id": iid, "text": "说明"} for iid in ids]
    if mode == "omit":
        items = []
    else:
        items.append({"id": "model-invented-id", "text": "不应新增"})
    _patch_llm(monkeypatch, [{
        "title": "错误包", "summary": "错误", "items": items,
    }])
    before = _issue_db_facts(db)
    completed = CliRunner().invoke(app, [
        "issues", "explain", "--batch-key", "batch-explain", "--db", str(db),
        "--llm-config", str(cfg),
    ])
    assert completed.exit_code == 2
    payload = json.loads(completed.stdout)
    assert payload["error"] == "llm_interaction_narrative_ids_mismatch"
    assert "Traceback" not in completed.output + completed.stderr
    assert AGENT_CLI_KEY not in completed.output + completed.stderr
    assert _issue_db_facts(db) == before


def test_issues_explain_cli_missing_db_is_not_created(tmp_path, monkeypatch):
    db = tmp_path / "no-such-explain.db"
    cfg = _write_agent_config(tmp_path)
    calls = _patch_llm(monkeypatch, [])
    completed = CliRunner().invoke(app, [
        "issues", "explain", "--batch-key", "b", "--db", str(db),
        "--llm-config", str(cfg),
    ])
    assert completed.exit_code == 2
    assert not db.exists() and calls == []


def _report_snapshot_facts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT rowid,* FROM report_snapshot ORDER BY rowid").fetchall()
        audits = conn.execute("SELECT COUNT(*) FROM audit_record").fetchone()[0]
        return rows, audits
    finally:
        conn.close()


def _setup_reports_explain_db(db_path, registry):
    conn = connect(db_path)
    migrate(conn)
    _m5_pay(conn, registry, "report-explain-pay")
    monthly_sealed = _m5_reports().build_monthly_report(
        conn, registry, period="2026-10", version="preview")
    _m5_reports().save_report_snapshot(
        conn, registry, period="2026-10", report_kind="monthly",
        version="sealed_original", payload=monthly_sealed)
    annual_preview = _m5_reports().build_annual_report(
        conn, registry, year="2026", version="preview")
    _m5_reports().save_report_snapshot(
        conn, registry, period="2026", report_kind="annual",
        version="sealed_original", payload=annual_preview)
    conn.close()


@pytest.mark.parametrize("kind,sealed", [
    ("monthly", False), ("monthly", True),
    ("annual", False), ("annual", True),
])
def test_reports_explain_cli_monthly_annual_preview_and_sealed(
        tmp_path, course_registry, monkeypatch, kind, sealed):
    db = tmp_path / f"report-explain-{kind}-{sealed}.db"
    _setup_reports_explain_db(db, course_registry)
    period = "2026-10" if kind == "monthly" else "2026"
    version = "sealed_original" if sealed else "preview"
    conn = connect(db)
    expected_report = (
        build_monthly_report(conn, course_registry, period=period,
                             version=version)
        if kind == "monthly" else
        build_annual_report(conn, course_registry, year=period,
                            version=version))
    conn.close()
    expected_hash = hashlib.sha256(json.dumps(
        expected_report, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()

    cfg = _write_agent_config(tmp_path)
    calls = _patch_llm(monkeypatch, [{
        "summary": "合成报告解读摘要", "highlights": ["只引用给定报告"],
        "caveats": ["覆盖与金额限制仍以确定性报告为准"],
    }])
    before = _report_snapshot_facts(db)
    args = ["reports", "explain", "--kind", kind, "--period", period,
            "--db", str(db), "--llm-config", str(cfg)]
    if sealed:
        args.append("--sealed-original")
    completed = CliRunner().invoke(app, args)
    assert completed.exit_code == 0, completed.output
    payload = _extract_json_output(completed.stdout)
    assert payload["report_kind"] == kind
    assert payload["version"] == version
    assert payload["source_report_sha256"] == expected_hash
    assert payload["summary"] == "合成报告解读摘要"
    assert len(calls) == 1 and calls[0]["feature"] == "report"
    assert _report_snapshot_facts(db) == before


@pytest.mark.parametrize("case,extra_args,expected_part", [
    ("bad_kind", ["--kind", "weekly", "--period", "2026-10"],
     "report_kind_must_be_monthly_or_annual"),
    ("missing_snapshot", ["--kind", "monthly", "--period", "2026-11",
                          "--sealed-original"], "原始快照不存在"),
    ("bad_month", ["--kind", "monthly", "--period", "not-a-month"],
     "非法月度周期"),
    ("bad_year", ["--kind", "annual", "--period", "20XX"], "非法年度"),
])
def test_reports_explain_cli_invalid_requests_never_call_llm(
        tmp_path, course_registry, monkeypatch, case, extra_args, expected_part):
    db = tmp_path / f"report-invalid-{case}.db"
    _setup_reports_explain_db(db, course_registry)
    cfg = _write_agent_config(tmp_path)
    calls = _patch_llm(monkeypatch, [])
    before = _report_snapshot_facts(db)
    completed = CliRunner().invoke(app, [
        "reports", "explain", *extra_args, "--db", str(db),
        "--llm-config", str(cfg),
    ])
    assert completed.exit_code == 2
    payload = json.loads(completed.stdout)
    assert payload["status"] == "error" and expected_part in payload["error"]
    assert calls == [] and _report_snapshot_facts(db) == before
    assert AGENT_CLI_KEY not in completed.output + completed.stderr
    assert "Traceback" not in completed.output + completed.stderr


def test_reports_explain_cli_model_error_and_missing_db_safe(
        tmp_path, course_registry, monkeypatch):
    db = tmp_path / "report-model-error.db"
    _setup_reports_explain_db(db, course_registry)
    cfg = _write_agent_config(tmp_path)
    _patch_llm(monkeypatch, [LLMTransportError("llm_network_error")])
    before = _report_snapshot_facts(db)
    completed = CliRunner().invoke(app, [
        "reports", "explain", "--kind", "monthly", "--period", "2026-10",
        "--db", str(db), "--llm-config", str(cfg),
    ])
    assert completed.exit_code == 2
    assert json.loads(completed.stdout)["error"] == "llm_network_error"
    assert AGENT_CLI_KEY not in completed.output + completed.stderr
    assert _report_snapshot_facts(db) == before

    missing_db = tmp_path / "reports-missing.db"
    completed_missing = CliRunner().invoke(app, [
        "reports", "explain", "--kind", "monthly", "--period", "2026-10",
        "--db", str(missing_db), "--llm-config", str(cfg),
    ])
    assert completed_missing.exit_code == 2 and not missing_db.exists()
