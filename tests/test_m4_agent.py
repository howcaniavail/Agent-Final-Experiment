"""M4-D：agent 工具层权限边界、有限循环与禁用对照（AGENT-001—006）。"""
import importlib
import json
import sqlite3
import sys
from dataclasses import replace
from types import ModuleType

import pytest
from conftest import inject
from pydantic import ValidationError

from bookkeeper.agent.planner import ScriptedPlanner
from bookkeeper.agent.tools import TOOLS, ToolError, call_tool
from bookkeeper.config import Profile
from bookkeeper.services.batch import run_batch
from bookkeeper.services.capture import register_gap
from bookkeeper.services.interaction import submit_feedback
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate

TARGET = "2026-12"
TOOL_ARGS = {
    "batch_run_or_resume": {"batch_key": "ag-extra", "target_period": TARGET},
    "pack_preview": {"batch_key": "ag-extra"},
    "pack_deliver": {"batch_key": "ag-extra"},
    "feedback_submit": {"batch_key": "ag-extra",
                        "feedback_batch_id": "fb-extra", "answers": []},
    "batch_status": {"batch_key": "ag-extra"},
    "event_show": {"event_id": "evt-extra"},
    "issues_list": {"status": "open"},
    "coverage_status": {},
}


def _pay(paid_at, amount=3000):
    return {"merchant": "未知商户XYZ", "paid_at": paid_at,
            "paid_amount_minor": amount,
            "consumption_kind": "ordinary_consumption"}


def _rows(conn, sql, *, exclude=()):
    return [{k: v for k, v in dict(r).items() if k not in exclude}
            for r in conn.execute(sql)]


def _snapshot(conn):
    """双库业务等价快照；只排除墙上时间，不排除业务关联或内容。"""
    batches = []
    for row in conn.execute("SELECT * FROM batch ORDER BY batch_key"):
        checkpoint = json.loads(row["checkpoint"] or "{}")
        checkpoint.pop("as_of_at", None)
        batches.append({
            "batch_key": row["batch_key"],
            "trigger_type": row["trigger_type"],
            "current_stage": row["current_stage"],
            "result": row["result"],
            "checkpoint": checkpoint,
        })
    return {
        "events": _rows(conn, "SELECT * FROM economic_event ORDER BY event_id"),
        "issues": _rows(conn, "SELECT * FROM issue ORDER BY issue_id"),
        "entries": _rows(conn, "SELECT * FROM ledger_entry ORDER BY entry_id",
                         exclude=("posted_at",)),
        "entry_event_links": _rows(
            conn, "SELECT entry_id, event_id, posting_key FROM ledger_entry"
            " ORDER BY entry_id"),
        "event_observation": _rows(
            conn, "SELECT * FROM event_observation"
            " ORDER BY event_id, observation_id"),
        "evidence_refs": _rows(
            conn, "SELECT observation_id, evidence_ref FROM observation"
            " ORDER BY observation_id"),
        "batches": batches,
        "gaps": _rows(conn, "SELECT * FROM coverage_gap ORDER BY gap_id",
                      exclude=("created_at",)),
        "precedents": _rows(
            conn, "SELECT * FROM classification_precedent"
            " ORDER BY precedent_id", exclude=("created_at", "updated_at")),
    }


def _register_gap(conn):
    return register_gap(
        conn, source_id="alipay", account_id="acc-1",
        range_start="2026-12-01", range_end="2026-12-02",
        reason="auth_expired")


def _deterministic_ids(monkeypatch):
    """按 ID 类型计数，保留完整跨表关联且避免双库随机 ID 假差异。"""
    from bookkeeper.services import (
        capture, helpers, ingest, interaction, posting, reconcile,
    )
    counters = {}

    def new_id(prefix):
        counters[prefix] = counters.get(prefix, 0) + 1
        return f"{prefix}-test-{counters[prefix]:04d}"

    for module in (capture, helpers, ingest, interaction, posting, reconcile):
        monkeypatch.setattr(module, "new_id", new_id)
    return counters.clear


@pytest.mark.parametrize("profile", [Profile.COURSE, Profile.PERSONAL])
def test_disabled_vs_scripted_equivalence(conn, tmp_path, profile,
                                           monkeypatch):
    """AGENT-001：双配置、全业务内容的禁用/ScriptedPlanner 路径一致。"""
    reset_ids = _deterministic_ids(monkeypatch)
    registry = load_registry(profile)
    category = "CO-FOOD" if profile is Profile.COURSE else "PE-FOOD"
    # 路径一：直接确定性调用
    inject(conn, record_type="payment", record_id="tx-ag1",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    _register_gap(conn)
    run_batch(conn, "ag-1", registry, target_period=TARGET)
    issue_id = conn.execute("SELECT issue_id FROM issue").fetchone()[0]
    submit_feedback(conn, registry, batch_key="ag-1",
                    feedback_batch_id="fb-ag1",
                    answers=[{"issue_id": issue_id, "category": category}])
    direct = _snapshot(conn)

    # 路径二：全新库经 ScriptedPlanner 编排（只允许授权工具）
    reset_ids()
    conn2 = connect(tmp_path / "agent.db")
    migrate(conn2)
    inject(conn2, record_type="payment", record_id="tx-ag1",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    _register_gap(conn2)
    ScriptedPlanner([{"tool": "batch_run_or_resume",
                      "args": {"batch_key": "ag-1",
                               "target_period": TARGET}}]).run(conn2,
                                                               registry)
    issue2 = conn2.execute("SELECT issue_id FROM issue").fetchone()[0]
    result = ScriptedPlanner([{
        "tool": "feedback_submit",
        "args": {"batch_key": "ag-1", "feedback_batch_id": "fb-ag1",
                 "answers": [{"issue_id": issue2,
                              "category": category}]}}]).run(conn2,
                                                             registry)
    assert result["status"] == "completed"
    assert direct["entries"] and direct["entry_event_links"]
    assert direct["precedents"] and direct["gaps"] and direct["evidence_refs"]
    assert _snapshot(conn2) == direct
    conn2.close()


def test_unauthorized_tool_rejected(conn, course_registry):
    """AGENT-002：未授权工具拒绝且零副作用（直接写账物理不可达）。"""
    for forbidden in ("write_entry", "apply_fallbacks",
                      "re_evaluate_event", "execute_sql", "read_file"):
        assert forbidden not in TOOLS
        with pytest.raises(ToolError):
            call_tool(conn, course_registry, forbidden, {})
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE actor='agent_tool'"
    ).fetchone()["c"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


def test_invalid_args_no_side_effects(conn, course_registry):
    """AGENT-003：非法参数拒绝且零副作用。"""
    with pytest.raises(ToolError):
        call_tool(conn, course_registry, "pack_preview", {"batch_key": 123})
    with pytest.raises(ToolError):
        call_tool(conn, course_registry, "feedback_submit",
                  {"batch_key": "b", "answers": "not-a-list"})
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE actor='agent_tool'"
    ).fetchone()["c"] == 0


@pytest.mark.parametrize("name,args", [
    (["coverage_status"], {}),
    ("coverage_status", ["not-a-mapping"]),
])
def test_invalid_action_types_no_side_effects(conn, course_registry,
                                               name, args):
    """AGENT-003：非法工具名/参数类型统一拒绝且零副作用。"""
    with pytest.raises(ToolError):
        call_tool(conn, course_registry, name, args)
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE actor='agent_tool'"
    ).fetchone()["c"] == 0


def test_max_steps_aborts_safely(conn, course_registry):
    """AGENT-004：超过最大规划步数安全终止。"""
    script = [{"tool": "coverage_status", "args": {}}] * 3
    result = ScriptedPlanner(script, max_steps=2).run(conn, course_registry)
    assert result["status"] == "aborted_max_steps"
    assert result["trace"] == []
    ok = ScriptedPlanner(script, max_steps=3).run(conn, course_registry)
    assert ok["status"] == "completed"
    assert len(ok["trace"]) == 3


def test_invalid_action_aborts_without_side_effects(conn, course_registry):
    """AGENT-005：脚本中的非法动作安全终止，已执行步骤可追溯。"""
    script = [
        {"tool": "coverage_status", "args": {}},
        {"tool": "delete_everything", "args": {}},
        {"tool": "coverage_status", "args": {}},
    ]
    result = ScriptedPlanner(script).run(conn, course_registry)
    assert result["status"] == "aborted_invalid_action"
    assert [t["tool"] for t in result["trace"]] == ["coverage_status",
                                                    "delete_everything"]
    assert result["trace"][1]["ok"] is False


@pytest.mark.parametrize("action", [
    None,
    {"tool": ["coverage_status"], "args": {}},
    {"tool": "coverage_status", "args": ["not-a-mapping"]},
    {"tool": "coverage_status", "args": None},
])
def test_malformed_action_aborts_without_side_effects(conn, course_registry,
                                                       action):
    """AGENT-005：畸形动作留下失败轨迹，安全终止且零副作用。"""
    result = ScriptedPlanner([action]).run(conn, course_registry)
    assert result["status"] == "aborted_invalid_action"
    assert len(result["trace"]) == 1
    assert result["trace"][0]["ok"] is False
    assert result["trace"][0]["error"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE actor='agent_tool'"
    ).fetchone()["c"] == 0


def test_agent_tool_audit_actor(conn, course_registry):
    """AGENT-006：工具调用以 actor=agent_tool 留痕，不含敏感载荷。"""
    inject(conn, record_type="payment", record_id="tx-ag6",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    run_batch(conn, "ag-6", course_registry, target_period=TARGET)
    call_tool(conn, course_registry, "pack_preview",
              {"batch_key": "ag-6"})
    row = conn.execute(
        "SELECT * FROM audit_record WHERE actor='agent_tool'").fetchone()
    assert row is not None
    assert row["action"] == "agent_tool"
    decision = json.loads(row["decision"])
    assert decision == {"tool": "pack_preview", "permission": "read"}
    secret = "AGENT-006-synthetic-secret"
    with pytest.raises(ToolError):
        call_tool(conn, course_registry, "coverage_status",
                  {"unexpected_argument": secret})
    agent_audits = conn.execute(
        "SELECT * FROM audit_record WHERE actor='agent_tool'").fetchall()
    assert len(agent_audits) == 1
    assert secret not in json.dumps(
        [dict(r) for r in agent_audits], ensure_ascii=False)


@pytest.mark.parametrize("name", list(TOOL_ARGS))
def test_unknown_fields_rejected_per_tool_without_side_effects(
        conn, course_registry, name):
    """AGENT-003：8 个工具统一禁止额外字段，错误不携带原始值。"""
    if name != "batch_run_or_resume":
        run_batch(conn, "ag-extra", course_registry, target_period=TARGET)
    before = _snapshot(conn)
    audits_before = _rows(conn, "SELECT * FROM audit_record ORDER BY audit_id")
    secret = f"synthetic-secret-{name}"
    args = {**TOOL_ARGS[name], "unexpected_argument": secret}
    with pytest.raises(ToolError) as caught:
        call_tool(conn, course_registry, name, args)
    message = str(caught.value)
    assert name in message
    assert "unexpected_argument" in message
    assert "extra_forbidden" in message
    assert "input_value" not in message
    assert "ValidationError" not in message
    assert secret not in message
    assert _snapshot(conn) == before
    assert _rows(conn, "SELECT * FROM audit_record ORDER BY audit_id") == \
        audits_before


def test_profile_is_registry_bound_not_tool_payload(conn, course_registry):
    """profile 由 Registry 注入，不得作为工具 payload 静默丢弃。"""
    with pytest.raises(ToolError) as caught:
        call_tool(conn, course_registry, "batch_run_or_resume", {
            "batch_key": "ag-profile", "target_period": TARGET,
            "profile": "course"})
    assert "profile" in str(caught.value)
    assert "extra_forbidden" in str(caught.value)
    assert conn.execute("SELECT COUNT(*) c FROM batch").fetchone()["c"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record").fetchone()["c"] == 0


@pytest.mark.parametrize("action_kind", ["non_dict", "bad_tool", "bad_args"])
def test_planner_trace_never_echoes_invalid_action_secrets(
        conn, course_registry, action_kind):
    secret = "planner-synthetic-secret"
    if action_kind == "non_dict":
        action = secret
    elif action_kind == "bad_tool":
        action = {"tool": [secret], "args": {}}
    else:
        action = {"tool": "pack_preview", "args": {
            "batch_key": secret, "unexpected_argument": True}}
    result = ScriptedPlanner([action]).run(conn, course_registry)
    assert result["status"] == "aborted_invalid_action"
    serialized = json.dumps(result, ensure_ascii=False)
    assert secret not in serialized
    assert "input_value" not in serialized
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE actor='agent_tool'"
    ).fetchone()["c"] == 0


@pytest.mark.parametrize("name", [
    "pack_preview", "pack_deliver", "feedback_submit", "batch_status",
])
def test_missing_batch_is_stable_tool_error(conn, course_registry, name):
    secret = "missing-batch-synthetic-secret"
    args = {**TOOL_ARGS[name], "batch_key": secret}
    with pytest.raises(ToolError) as caught:
        call_tool(conn, course_registry, name, args)
    assert "batch_not_found" in str(caught.value)
    assert secret not in str(caught.value)
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE actor='agent_tool'"
    ).fetchone()["c"] == 0


def test_missing_event_and_invalid_issue_status_are_tool_errors(
        conn, course_registry):
    with pytest.raises(ToolError) as missing:
        call_tool(conn, course_registry, "event_show",
                  {"event_id": "missing-event-synthetic-secret"})
    assert "event_not_found" in str(missing.value)
    assert "missing-event-synthetic-secret" not in str(missing.value)
    with pytest.raises(ToolError) as invalid:
        call_tool(conn, course_registry, "issues_list",
                  {"status": "invalid-status-synthetic-secret"})
    assert "status" in str(invalid.value)
    assert "literal_error" in str(invalid.value)
    assert "invalid-status-synthetic-secret" not in str(invalid.value)


def _setup_feedback_batches(conn, registry):
    inject(conn, record_type="payment", record_id="tx-feedback-main",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    run_batch(conn, "ag-feedback-main", registry, target_period=TARGET)
    main_issue = conn.execute(
        "SELECT issue_id FROM issue ORDER BY issue_id LIMIT 1"
    ).fetchone()["issue_id"]
    inject(conn, record_type="payment", record_id="tx-feedback-other",
           normalized=_pay("2026-12-21T10:00:00+08:00"))
    run_batch(conn, "ag-feedback-other", registry, target_period=TARGET)
    other_issue = conn.execute(
        "SELECT issue_id FROM issue WHERE issue_id!=? ORDER BY issue_id LIMIT 1",
        (main_issue,)).fetchone()["issue_id"]
    return main_issue, other_issue


def _feedback_side_effects(conn):
    return {
        "business": _snapshot(conn),
        "audits": _rows(conn, "SELECT * FROM audit_record ORDER BY audit_id"),
        "answers": conn.execute(
            "SELECT COUNT(*) c FROM audit_record WHERE action='answer_issue'"
        ).fetchone()["c"],
        "no_progress": conn.execute(
            "SELECT COUNT(*) c FROM audit_record WHERE action='no_progress_mark'"
        ).fetchone()["c"],
        "fallbacks": conn.execute(
            "SELECT COUNT(*) c FROM audit_record WHERE action='fallback'"
        ).fetchone()["c"],
        "entries": conn.execute(
            "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"],
    }


@pytest.mark.parametrize("case", ["missing", "cross_batch", "mixed"])
def test_feedback_issue_not_in_batch_preflight_has_zero_side_effects(
        conn, course_registry, case):
    main_issue, other_issue = _setup_feedback_batches(conn, course_registry)
    secret = f"feedback-{case}-synthetic-secret"
    invalid_id = other_issue if case == "cross_batch" else secret
    invalid = {"issue_id": invalid_id, "category": "CO-FOOD"}
    answers = ([{"issue_id": main_issue, "category": "CO-FOOD"}, invalid]
               if case == "mixed" else [invalid])
    before = _feedback_side_effects(conn)
    with pytest.raises(ToolError) as caught:
        call_tool(conn, course_registry, "feedback_submit", {
            "batch_key": "ag-feedback-main", "feedback_batch_id": "fb-invalid",
            "answers": answers})
    message = str(caught.value)
    assert "feedback_submit: answers.issue_id: issue_not_in_batch" in message
    assert invalid_id not in message
    assert "input_value" not in message
    assert _feedback_side_effects(conn) == before


def test_feedback_invalid_issue_planner_aborts_without_secret_or_side_effects(
        conn, course_registry):
    main_issue, _ = _setup_feedback_batches(conn, course_registry)
    secret = "feedback-planner-synthetic-secret"
    before = _feedback_side_effects(conn)
    result = ScriptedPlanner([{
        "tool": "feedback_submit",
        "args": {"batch_key": "ag-feedback-main",
                 "feedback_batch_id": "fb-planner-invalid",
                 "answers": [{"issue_id": secret, "category": "CO-FOOD"}]}},
        {"tool": "feedback_submit",
         "args": {"batch_key": "ag-feedback-main",
                  "feedback_batch_id": "fb-must-not-run",
                  "answers": [{"issue_id": main_issue,
                               "category": "CO-FOOD"}]}},
    ]).run(conn, course_registry)
    assert result["status"] == "aborted_invalid_action"
    assert len(result["trace"]) == 1
    assert result["trace"][0]["ok"] is False
    assert "issue_not_in_batch" in result["trace"][0]["error"]
    serialized = json.dumps(result, ensure_ascii=False)
    assert secret not in serialized
    assert "input_value" not in serialized
    assert _feedback_side_effects(conn) == before


def test_feedback_empty_answers_remain_legal(conn, course_registry):
    main_issue, _ = _setup_feedback_batches(conn, course_registry)
    result = call_tool(conn, course_registry, "feedback_submit", {
        "batch_key": "ag-feedback-main", "feedback_batch_id": "fb-empty",
        "answers": []})
    assert result["replayed"] is False
    assert result["answered"] == []
    assert result["no_progress"] == [main_issue]
    assert result["fallbacks"]["deferred"] == []
    issue = conn.execute("SELECT status, no_progress_count FROM issue"
                         " WHERE issue_id=?", (main_issue,)).fetchone()
    assert issue["status"] == "pending"
    assert issue["no_progress_count"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


def test_all_tool_outputs_validate_and_batch_status_has_checkpoint(
        conn, course_registry):
    assert set(TOOLS) == set(TOOL_ARGS)
    assert all(spec.output_model is not None for spec in TOOLS.values())
    inject(conn, record_type="payment", record_id="tx-output",
           normalized=_pay("2026-12-20T10:00:00+08:00"))
    summary = call_tool(conn, course_registry, "batch_run_or_resume",
                        {"batch_key": "ag-output", "target_period": TARGET})
    assert summary["batch_key"] == "ag-output"
    pack = call_tool(conn, course_registry, "pack_preview",
                     {"batch_key": "ag-output"})
    assert pack["target_period"] == TARGET
    delivered = call_tool(conn, course_registry, "pack_deliver",
                          {"batch_key": "ag-output"})
    assert delivered["pack_hash"] == pack["pack_hash"]
    status = call_tool(conn, course_registry, "batch_status",
                       {"batch_key": "ag-output"})
    assert status["current_stage"] == "awaiting_feedback"
    assert status["checkpoint"]["target_period"] == TARGET
    assert status["checkpoint"]["created_event_ids"]
    event_id = conn.execute("SELECT event_id FROM economic_event").fetchone()[0]
    assert call_tool(conn, course_registry, "event_show",
                     {"event_id": event_id})["event_id"] == event_id
    issues = call_tool(conn, course_registry, "issues_list",
                       {"status": "pending"})
    assert issues and issues[0]["status"] == "pending"
    assert call_tool(conn, course_registry, "coverage_status", {}) == {
        "cursors": [], "gaps": [], "contracts": []}
    feedback = call_tool(conn, course_registry, "feedback_submit", {
        "batch_key": "ag-output", "feedback_batch_id": "fb-output",
        "answers": [{"issue_id": issues[0]["issue_id"],
                     "category": "CO-FOOD"}]})
    assert feedback["replayed"] is False


def test_invalid_output_raises_validation_error_not_tool_error(
        conn, course_registry, monkeypatch):
    spec = TOOLS["coverage_status"]
    monkeypatch.setitem(TOOLS, "coverage_status", replace(
        spec, invoke=lambda conn, registry, payload: {"cursors": []}))
    with pytest.raises(ValidationError) as caught:
        call_tool(conn, course_registry, "coverage_status", {})
    assert not isinstance(caught.value, ToolError)
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE actor='agent_tool'"
    ).fetchone()["c"] == 0


@pytest.mark.parametrize("error", [
    PostingConflictError("posting conflict"),
    sqlite3.OperationalError("database failure"),
    ValueError("unclassified service value error"),
])
def test_service_exceptions_are_not_blanket_downgraded(
        conn, course_registry, monkeypatch, error):
    def fail(conn, registry, payload):
        raise error

    monkeypatch.setitem(TOOLS, "batch_run_or_resume", replace(
        TOOLS["batch_run_or_resume"], invoke=fail))
    with pytest.raises(type(error)) as caught:
        call_tool(conn, course_registry, "batch_run_or_resume",
                  {"batch_key": "ag-error"})
    assert caught.value is error
    assert conn.execute(
        "SELECT COUNT(*) c FROM audit_record WHERE actor='agent_tool'"
    ).fetchone()["c"] == 0


def test_cli_run_batch_forwards_target_period(conn, course_registry,
                                               monkeypatch):
    fake_typer = ModuleType("typer")

    class FakeTyper:
        def __init__(self, *args, **kwargs):
            pass

        def add_typer(self, *args, **kwargs):
            pass

        def command(self, *args, **kwargs):
            return lambda function: function

    fake_typer.Typer = FakeTyper
    fake_typer.Option = lambda default=None, *args, **kwargs: default
    fake_typer.echo = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "typer", fake_typer)
    monkeypatch.delitem(sys.modules, "bookkeeper.cli.main", raising=False)
    cli = importlib.import_module("bookkeeper.cli.main")
    monkeypatch.setitem(sys.modules, "bookkeeper.cli.main", cli)
    monkeypatch.setattr(cli, "_conn", lambda db: conn)
    monkeypatch.setattr(cli, "load_registry", lambda profile: course_registry)
    seen = {}

    def fake_run_batch(conn_arg, batch_key, registry, **kwargs):
        seen.update(batch_key=batch_key, registry=registry, **kwargs)
        return {"batch_key": batch_key, "result": "completed"}

    monkeypatch.setattr(cli, "run_batch", fake_run_batch)
    cli.cmd_run_batch("cli-target", profile=Profile.COURSE, db=None,
                      target_period=TARGET)
    assert seen == {"batch_key": "cli-target", "registry": course_registry,
                    "target_period": TARGET}
