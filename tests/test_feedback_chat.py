"""`issues chat` 自然语言互动会话：抽取边界、确认门禁与端到端测试。"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from conftest import inject
from typer.testing import CliRunner

from bookkeeper.cli.chat import run_interaction_chat
from bookkeeper.cli.main import app
from bookkeeper.llm.client import LLMClient, LLMResponseError, LLMTransportError
from bookkeeper.llm.feedback_extract import extract_feedback_answers
from bookkeeper.services.batch import run_batch
from bookkeeper.services.interaction import build_interaction_pack
from bookkeeper.storage import connect, migrate

UNKNOWN_MERCHANT = {
    "merchant": "未知商户XYZ",
    "paid_at": "2026-12-20T10:00:00+08:00",
    "paid_amount_minor": 3000,
    "consumption_kind": "ordinary_consumption",
}


class _FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _QueueIO:
    def __init__(self, inputs=None, confirms=()):
        self.inputs = list(inputs or [])
        self.confirms = list(confirms)
        self.prompts = []

    def read(self, prompt_text: str) -> str:
        self.prompts.append(prompt_text)
        if not self.inputs:
            raise EOFError("test input exhausted")
        return self.inputs.pop(0)

    def confirm(self, msg: str, default: bool = True) -> bool:
        if not self.confirms:
            return default
        return self.confirms.pop(0)


def _setup_unknown_batch(conn, registry, batch_key="b-chat-1"):
    inject(conn, record_type="payment", record_id="tx-u1",
           normalized=UNKNOWN_MERCHANT)
    run_batch(conn, batch_key, registry)
    pack = build_interaction_pack(conn, batch_key=batch_key, registry=registry)
    return pack["sections"]["new_this_batch"][0]


def _audit_answer_count(conn) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='answer_issue'"
    ).fetchone()[0]


# ---------------- 纯抽取层测试（不写库） ----------------

def _items():
    return [{"issue_id": "iss-1", "issue_type": "classification",
             "merchant": "未知商户XYZ"}]


def test_extract_accepts_valid_answer_and_scenario_scope(course_registry):
    client = _FakeClient([{
        "answers": [{
            "issue_id": "iss-1", "category": "CO-FOOD",
            "precedent_scope": "scenario",
        }],
    }])
    answers = extract_feedback_answers(
        items=_items(), user_text="这笔算餐饮，以后这家店都算餐饮",
        registry=course_registry, client=client)
    assert answers == [{
        "issue_id": "iss-1", "category": "CO-FOOD",
        "precedent_scope": "scenario",
    }]
    assert client.calls[0]["feature"] == "interaction"


@pytest.mark.parametrize("payload,expected_code", [
    ({"answers": [{"issue_id": "iss-fake", "category": "CO-FOOD"}]},
     "llm_feedback_unknown_issue"),
    ({"answers": [{"issue_id": "iss-1", "category": "CO-NOPE"}]},
     "llm_feedback_unknown_category"),
    ({"answers": [{"issue_id": "iss-1", "category": "CO-FOOD"},
                  {"issue_id": "iss-1", "category": "CO-DAILY"}]},
     "llm_feedback_duplicate_issue"),
    ({"answers": [{"issue_id": "iss-1", "category": "CO-FOOD",
                   "amount_minor": 3000}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "amount_minor": -1}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "amount_minor": "30.00"}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "category": "CO-FOOD",
                   "status": "resolved"}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1"}]},
     "llm_feedback_extract_invalid"),
])
def test_extract_rejects_unsafe_model_output(payload, expected_code,
                                            course_registry):
    client = _FakeClient([payload])
    with pytest.raises(LLMResponseError, match=expected_code):
        extract_feedback_answers(
            items=_items(), user_text="第1笔算餐饮",
            registry=course_registry, client=client)


def test_extract_rejects_invalid_consumption_kind(course_registry):
    client = _FakeClient([{
        "answers": [{"issue_id": "iss-1", "consumption_kind": "buy_house"}],
    }])
    items = [{"issue_id": "iss-1", "issue_type": "consumption_kind_unknown"}]
    with pytest.raises(LLMResponseError, match="llm_feedback_invalid_kind"):
        extract_feedback_answers(items=items, user_text="这是买房",
                                 registry=course_registry, client=client)


def test_extract_empty_candidates_never_calls_llm(course_registry):
    client = _FakeClient([])
    assert extract_feedback_answers(
        items=[], user_text="第1笔算餐饮",
        registry=course_registry, client=client) == []
    assert client.calls == []


@pytest.mark.parametrize("bad_text", ["", "   ", "a" * 4001, None])
def test_extract_rejects_invalid_user_text_without_llm_call(bad_text,
                                                           course_registry):
    client = _FakeClient([])
    with pytest.raises(LLMResponseError, match="llm_feedback_input_invalid"):
        extract_feedback_answers(items=_items(), user_text=bad_text,
                                 registry=course_registry, client=client)
    assert client.calls == []


# ---------------- 会话循环测试（真实 SQLite 内核） ----------------

def test_chat_confirm_then_resolve_updates_db(conn, course_registry):
    item = _setup_unknown_batch(conn, course_registry)
    client = _FakeClient([{
        "answers": [{"issue_id": item["issue_id"], "category": "CO-FOOD"}],
    }])
    io = _QueueIO(["这笔算餐饮伙食"])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client,
        read_line=io.read, confirm_fn=io.confirm,
        echo=lambda line: lines.append(line))

    assert result["stopped_reason"] == "no_open_questions"
    assert len(result["submissions"]) == 1
    assert result["submissions"][0]["feedback_batch_id"].startswith("fb-chat-")
    row = conn.execute("SELECT status, no_progress_count FROM issue").fetchone()
    assert row["status"] == "resolved"
    assert row["no_progress_count"] == 0
    event = conn.execute("SELECT category_id FROM economic_event").fetchone()
    assert event["category_id"] == "CO-FOOD"
    joined = "\n".join(lines)
    assert "未知商户XYZ" in joined
    assert "30.00元" in joined
    assert "确认以上" not in joined  # 确认提示由 confirm_fn 接收
    assert len(client.calls) == 1
    # 喂给模型的候选上下文必须带商户信息
    user_payload = client.calls[0]["messages"][1]["content"]
    assert "未知商户XYZ" in user_payload


def test_chat_default_batch_key_picks_last_delivered_batch(conn,
                                                           course_registry):
    item = _setup_unknown_batch(conn, course_registry, batch_key="b-auto-1")
    client = _FakeClient([{
        "answers": [{"issue_id": item["issue_id"], "category": "CO-FOOD"}],
    }])
    result = run_interaction_chat(
        conn, course_registry, client=client,
        read_line=_QueueIO(["伙食"]).read,
        confirm_fn=_QueueIO([], [True]).confirm)
    assert result["batch_key"] == "b-auto-1"
    assert result["submissions"][0]["batch_key"] == "b-auto-1"


def test_chat_user_decline_confirm_writes_nothing(conn, course_registry):
    _setup_unknown_batch(conn, course_registry)
    item_id = conn.execute("SELECT issue_id FROM issue").fetchone()["issue_id"]
    client = _FakeClient([{"answers": [{"issue_id": item_id,
                                       "category": "CO-FOOD"}]}])
    before_audit = _audit_answer_count(conn)
    io = _QueueIO(["这笔算餐饮", "退出"], confirms=[False])
    result = run_interaction_chat(
        conn, course_registry, client=client,
        read_line=io.read, confirm_fn=io.confirm, echo=lambda _: None)
    assert result["stopped_reason"] == "user_exit"
    assert result["submissions"] == []
    row = conn.execute("SELECT status, no_progress_count FROM issue").fetchone()
    assert row["status"] == "pending"
    assert row["no_progress_count"] == 0
    assert _audit_answer_count(conn) == before_audit


def test_chat_empty_extraction_does_not_count_no_progress(conn,
                                                         course_registry):
    _setup_unknown_batch(conn, course_registry)
    client = _FakeClient([{"answers": []}])
    lines: list[str] = []
    io = _QueueIO(["今天天气不错", "退出"])
    result = run_interaction_chat(
        conn, course_registry, client=client,
        read_line=io.read, confirm_fn=io.confirm,
        echo=lambda line: lines.append(line))
    assert result["submissions"] == []
    assert conn.execute("SELECT no_progress_count FROM issue").fetchone()[0] == 0
    assert any("本次不提交（不会记无进展）" in line for line in lines)


def test_chat_transport_error_is_safe_and_continues(conn, course_registry):
    item = _setup_unknown_batch(conn, course_registry)
    secret_text = "secret-payload-must-not-leak"
    client = _FakeClient([
        LLMTransportError("llm_network_error"),
        {"answers": [{"issue_id": item["issue_id"], "category": "CO-FOOD"}]},
    ])
    lines: list[str] = []
    io = _QueueIO(["这笔伙食", "这笔是伙食费"])
    result = run_interaction_chat(
        conn, course_registry, client=client,
        read_line=io.read, confirm_fn=_QueueIO([], [True]).confirm,
        echo=lambda line: lines.append(line))
    assert len(result["submissions"]) == 1
    assert conn.execute("SELECT status FROM issue").fetchone()[0] == "resolved"
    assert secret_text not in "\n".join(lines)
    assert any("llm_network_error" in line for line in lines)


def test_chat_untouched_question_warns_and_marks_no_progress(conn,
                                                            course_registry):
    inject(conn, record_type="payment", record_id="tx-a", normalized={
        **UNKNOWN_MERCHANT, "merchant": "未知商户甲", "paid_amount_minor": 1100,
    })
    inject(conn, record_type="payment", record_id="tx-b", normalized={
        **UNKNOWN_MERCHANT, "merchant": "未知商户乙", "paid_amount_minor": 2200,
    })
    run_batch(conn, "b-two", course_registry)
    pack = build_interaction_pack(conn, batch_key="b-two",
                                  registry=course_registry)
    items = pack["sections"]["new_this_batch"]
    assert len(items) == 2
    first, second = items[0]["issue_id"], items[1]["issue_id"]

    client = _FakeClient([{"answers": [{"issue_id": first,
                                       "category": "CO-FOOD"}]}])
    lines: list[str] = []
    io = _QueueIO(["只回答第1笔是伙食", "退出"], confirms=[True])
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-two",
        read_line=io.read, confirm_fn=io.confirm,
        echo=lambda line: lines.append(line))

    assert len(result["submissions"]) == 1
    rows = {r["issue_id"]: r for r in conn.execute(
        "SELECT issue_id, status, no_progress_count FROM issue").fetchall()}
    assert rows[first]["status"] == "resolved"
    assert rows[second]["status"] == "pending"
    assert rows[second]["no_progress_count"] == 1
    assert any("提交后将各记 1 次无进展" in line for line in lines)


def test_chat_max_rounds_stops_safely(conn, course_registry):
    _setup_unknown_batch(conn, course_registry)
    client = _FakeClient([{"answers": []}, {"answers": []}])
    io = _QueueIO(["无关闲聊1", "无关闲聊2"])
    result = run_interaction_chat(
        conn, course_registry, client=client, max_rounds=2,
        read_line=io.read, confirm_fn=io.confirm, echo=lambda _: None)
    assert result["stopped_reason"] == "max_rounds"
    assert result["rounds_used"] == 2
    assert _audit_answer_count(conn) == 0


def test_chat_unsupported_issue_type_not_sent_to_llm(conn, course_registry):
    _setup_unknown_batch(conn, course_registry)
    # 额外插入一条 answer_issue 不支持直接文字回答的关联歧义问题
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution, fallback_record)"
        " VALUES ('iss-link-1', 'link_ambiguous', 'event:ev-none', 'pending',"
        " 1, 1, 0, NULL, '2026-12', 1, '[]', NULL, NULL)")
    client = _FakeClient([])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client,
        read_line=_QueueIO(["退出"]).read, confirm_fn=_QueueIO().confirm,
        echo=lambda line: lines.append(line))
    assert result["stopped_reason"] == "user_exit"
    assert client.calls == []
    assert any("不直接接收文字答案" in line for line in lines)


# ---------------- CLI 接线测试 ----------------

def _write_llm_config(tmp_path, *, enabled: bool = True):
    cfg = tmp_path / "llm.yaml"
    cfg.write_text(
        f"enabled: {str(enabled).lower()}\n"
        "base_url: https://api.example.test/v1\n"
        "api_key: cli-chat-secret-key\n"
        "models: {text: text-model, vision: vision-model}\n",
        encoding="utf-8")
    return cfg


def test_cli_issues_chat_end_to_end(tmp_path, monkeypatch, course_registry):
    db_path = tmp_path / "cli-chat.db"
    setup_conn = connect(db_path)
    migrate(setup_conn)
    item = _setup_unknown_batch(setup_conn, course_registry, batch_key="b-cli")
    setup_conn.close()

    calls = []

    def fake_complete(self, *, feature, messages, max_output_tokens=None):
        calls.append(feature)
        assert "cli-chat-secret-key" not in str(messages)
        return {"answers": [{"issue_id": item["issue_id"],
                             "category": "CO-FOOD"}]}

    monkeypatch.setattr(LLMClient, "complete_json", fake_complete)
    cfg = _write_llm_config(tmp_path)
    runner = CliRunner()
    completed = runner.invoke(app, [
        "issues", "chat", "--db", str(db_path), "--batch-key", "b-cli",
        "--profile", "course", "--llm-config", str(cfg),
    ], input="这笔算餐饮\ny\n")

    assert completed.exit_code == 0, completed.output
    assert calls == ["interaction"]
    assert "cli-chat-secret-key" not in completed.output
    verify_conn = sqlite3.connect(str(db_path))
    assert verify_conn.execute("SELECT status FROM issue").fetchone()[0] == "resolved"
    verify_conn.close()


def test_cli_issues_chat_fails_fast_when_llm_disabled(tmp_path):
    cfg = _write_llm_config(tmp_path, enabled=False)
    db_path = tmp_path / "should-not-exist.db"
    completed = CliRunner().invoke(app, [
        "issues", "chat", "--db", str(db_path), "--llm-config", str(cfg),
    ])
    assert completed.exit_code == 2
    assert "llm_disabled" in completed.output
    assert not db_path.exists()



# ---------------- M9 第 1 轮审查整改：R-01/R-02/R-03 与对抗边界 ----------------

import json  # noqa: E402

from bookkeeper.cli import chat as chat_module  # noqa: E402
from bookkeeper.config import Profile  # noqa: E402
from bookkeeper.llm.config import LLMError  # noqa: E402
from bookkeeper.services import interaction as interaction_module  # noqa: E402
from bookkeeper.services.helpers import audit  # noqa: E402
from bookkeeper.services.interaction import submit_feedback  # noqa: E402
from bookkeeper.services.rules import load_registry  # noqa: E402


def _insert_test_issue(conn, issue_id, issue_type, *, status="pending",
                       no_progress=0, batch_key, delivered=True,
                       scope="event:event-custom"):
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution, fallback_record)"
        " VALUES (?,?,?,?,0,1,?,NULL,'2026-12',1,'[]',NULL,NULL)",
        (issue_id, issue_type, scope, status, no_progress),
    )
    if delivered:
        audit(conn, action="deliver_issue", result="ok", batch_id=batch_key,
              issue_id=issue_id,
              decision=json.dumps({"issue_version": 1}))


def _setup_two_issues(conn, registry, batch_key="b-chat-two"):
    for suffix, merchant, amount in (("a", "未知商户甲", 1100),
                                     ("b", "未知商户乙", 2200)):
        inject(conn, record_type="payment", record_id=f"tx-{batch_key}-{suffix}",
               normalized={**UNKNOWN_MERCHANT, "merchant": merchant,
                           "paid_amount_minor": amount})
    run_batch(conn, batch_key, registry)
    pack = build_interaction_pack(conn, batch_key=batch_key, registry=registry)
    items = pack["sections"]["new_this_batch"]
    assert len(items) == 2
    return items[0]["issue_id"], items[1]["issue_id"]


def _guard_audit_count(conn, feedback_id=None) -> int:
    sql = ("SELECT COUNT(*) FROM audit_record WHERE action='answer_issue'"
           " AND result IN ('feedback:resolved','feedback:reopened',"
           "'feedback:no_progress')")
    params = ()
    if feedback_id is not None:
        sql += " AND json_extract(decision,'$.feedback_batch_id')=?"
        params = (feedback_id,)
    return conn.execute(sql, params).fetchone()[0]


def test_chat_r02_filters_open_and_undelivered_from_llm_and_warning(
        conn, course_registry):
    item = _setup_unknown_batch(conn, course_registry)
    real_id = item["issue_id"]
    scope = item["scope"]
    _insert_test_issue(conn, "iss-open-old-delivery", "classification",
                       status="open", batch_key="b-chat-1", delivered=True,
                       scope=scope)
    _insert_test_issue(conn, "iss-pending-no-delivery", "classification",
                       status="pending", batch_key="b-chat-1", delivered=False,
                       scope=scope)
    # 固定终态批次避免本测试内反馈恢复顺带投递 open 项，专测候选过滤本身。
    conn.execute("UPDATE batch SET current_stage='completed' WHERE batch_key='b-chat-1'")
    client = _FakeClient([{
        "answers": [{"issue_id": real_id, "category": "CO-FOOD"}],
    }])
    io = _QueueIO(["这笔算伙食", "退出"], confirms=[True])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-1",
        read_line=io.read, confirm_fn=io.confirm,
        echo=lambda line: lines.append(line))

    assert result["stopped_reason"] == "no_open_questions"
    assert result["rounds_used"] == 1
    assert len(client.calls) == 1
    sent = json.loads(client.calls[0]["messages"][1]["content"])
    assert [i["issue_id"] for i in sent["candidate_issues"]] == [real_id]
    joined = "\n".join(lines)
    assert all("iss-open-old-delivery" not in line for line in lines
               if "当前无进展" in line)
    # open 项可作为只读去向提示展示，但绝不进入警告或候选。
    warning_lines = [line for line in lines if "提交后将各记 1 次无进展" in line]
    assert warning_lines == []
    assert "待投递／待后续投递处理" in joined
    rows = {r["issue_id"]: r for r in conn.execute(
        "SELECT issue_id, status, no_progress_count FROM issue").fetchall()}
    assert rows["iss-open-old-delivery"]["status"] == "open"
    assert rows["iss-open-old-delivery"]["no_progress_count"] == 0
    assert rows["iss-pending-no-delivery"]["status"] == "pending"
    assert rows["iss-pending-no-delivery"]["no_progress_count"] == 0
    assert rows[real_id]["status"] == "resolved"


def test_chat_warning_set_matches_kernel_untouched_pending_including_link(
        conn, course_registry):
    item = _setup_unknown_batch(conn, course_registry)
    real_id = item["issue_id"]
    _insert_test_issue(conn, "iss-link-pending", "link_ambiguous",
                       status="pending", no_progress=0,
                       batch_key="b-chat-1", delivered=True, scope=item["scope"])
    _insert_test_issue(conn, "iss-open-extra", "classification",
                       status="open", no_progress=0,
                       batch_key="b-chat-1", delivered=True, scope=item["scope"])
    client = _FakeClient([{
        "answers": [{"issue_id": real_id, "category": "CO-FOOD"}],
    }])
    io = _QueueIO(["只回答分类问题", "退出"], confirms=[True])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-1",
        read_line=io.read, confirm_fn=io.confirm,
        echo=lambda line: lines.append(line))

    assert len(result["submissions"]) == 1
    joined = "\n".join(lines)
    link_warning = [line for line in lines
                    if "[iss-link-pending]" in line and "提交后将各记" not in line
                    and "当前无进展 0 次" in line]
    assert link_warning and any("仅提示计数，本命令不接收其文字答案" in line
                                for line in link_warning)
    assert "iss-open-extra" not in joined
    rows = {r["issue_id"]: r for r in conn.execute(
        "SELECT issue_id, status, no_progress_count FROM issue").fetchall()}
    assert rows[real_id]["status"] == "resolved"
    assert rows["iss-link-pending"]["status"] == "pending"
    assert rows["iss-link-pending"]["no_progress_count"] == 1
    assert rows["iss-open-extra"]["status"] == "open"
    assert rows["iss-open-extra"]["no_progress_count"] == 0


def test_chat_r01a_post_confirm_precheck_blocks_without_calling_submit(
        conn, course_registry, monkeypatch):
    first, second = _setup_two_issues(conn, course_registry)
    client = _FakeClient([{
        "answers": [{"issue_id": first, "category": "CO-FOOD"},
                    {"issue_id": second, "category": "CO-DAILY"}],
    }])
    real_submit = chat_module.submit_feedback
    calls = []

    def spy_submit(*args, **kwargs):
        calls.append((args, kwargs))
        return real_submit(*args, **kwargs)

    monkeypatch.setattr(chat_module, "submit_feedback", spy_submit)

    def mutate_on_confirm(msg, default=True):
        conn.execute("UPDATE issue SET status='deferred' WHERE issue_id=?",
                     (second,))
        return True

    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, max_rounds=1,
        read_line=_QueueIO(["两笔分别伙食和日用"]).read,
        confirm_fn=mutate_on_confirm, echo=lambda line: lines.append(line))

    assert calls == []
    assert result["submissions"] == []
    assert result["rounds_used"] == 1
    assert any("提交前校验未通过，本次未调用 submit_feedback、未写入反馈" in line
               for line in lines)
    assert _guard_audit_count(conn) == 0
    assert conn.execute("SELECT no_progress_count FROM issue WHERE issue_id=?",
                        (first,)).fetchone()[0] == 0


def test_chat_precheck_rejects_bad_scope_or_mixed_primary_before_submit(
        conn, course_registry, monkeypatch):
    item = _setup_unknown_batch(conn, course_registry)
    bad_payloads = [
        [{"issue_id": item["issue_id"], "category": "CO-FOOD",
          "precedent_scope": "forever"}],
        [{"issue_id": item["issue_id"], "category": "CO-FOOD",
          "amount_minor": 100}],
        [{"issue_id": item["issue_id"], "amount_minor": True}],
    ]
    for payload in bad_payloads:
        monkeypatch.setattr(chat_module, "extract_feedback_answers",
                            lambda **kwargs: payload)
        real_submit = chat_module.submit_feedback
        called = []

        def spy(*args, **kwargs):
            called.append(1)
            return real_submit(*args, **kwargs)

        monkeypatch.setattr(chat_module, "submit_feedback", spy)
        lines: list[str] = []
        result = run_interaction_chat(
            conn, course_registry, client=_FakeClient([]), max_rounds=1,
            read_line=_QueueIO(["分类"]).read, confirm_fn=lambda *a, **k: True,
            echo=lambda line: lines.append(line))
        monkeypatch.undo()
        assert called == []
        assert result["submissions"] == []
        assert any("提交前校验未通过" in line for line in lines)
    assert _guard_audit_count(conn) == 0


def test_chat_r01b_second_answer_failure_reconciles_partial_application(
        conn, course_registry, monkeypatch):
    first, second = _setup_two_issues(conn, course_registry)
    real_answer = interaction_module.answer_issue

    def fail_second(conn_arg, registry_arg, issue_id, **kwargs):
        if issue_id == second:
            raise ValueError("synthetic_second_failure_with_secret_token")
        return real_answer(conn_arg, registry_arg, issue_id, **kwargs)

    monkeypatch.setattr(interaction_module, "answer_issue", fail_second)
    client = _FakeClient([{
        "answers": [{"issue_id": first, "category": "CO-FOOD"},
                    {"issue_id": second, "category": "CO-DAILY"}],
    }])
    io = _QueueIO(["两笔分别伙食日用", "退出"], confirms=[True])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-two",
        read_line=io.read, confirm_fn=io.confirm,
        echo=lambda line: lines.append(line))

    assert result["stopped_reason"] == "user_exit"
    assert len(result["submissions"]) == 1
    rec = result["submissions"][0]
    assert rec["reconciled_after_error"] is True
    assert rec["reconcile_status"] == "ok"
    assert rec["exception_type"] == "ValueError"
    assert rec["answered"] == [{"issue_id": first, "result": "resolved"}]
    assert rec["no_progress"] == []
    assert rec["closed"] is False
    assert rec["unapplied_answer_issue_ids"] == [second]
    assert isinstance(rec["batch_stage_after_error"], str)
    assert "resume" not in rec and "fallbacks" not in rec
    assert rec["error"] == "submit_feedback_value_error"
    assert "synthetic_second_failure_with_secret_token" not in json.dumps(rec)

    states = {r["issue_id"]: r for r in conn.execute(
        "SELECT issue_id, status, no_progress_count FROM issue").fetchall()}
    assert states[first]["status"] == "resolved"
    assert states[second]["status"] == "pending"
    assert states[second]["no_progress_count"] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='feedback_batch_closed'"
        " AND json_extract(decision,'$.feedback_batch_id')=?",
        (rec["feedback_batch_id"],)).fetchone()[0] == 0
    joined = "\n".join(lines)
    assert "部分已应用（本反馈未关闭）" in joined
    assert first in joined and second in joined
    assert "全部未写入" not in joined and "已完全恢复" not in joined


def test_chat_r01c_reconcile_ignores_other_feedback_resolution(
        conn, course_registry, monkeypatch):
    item = _setup_unknown_batch(conn, course_registry)
    issue_id = item["issue_id"]
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    real_submit = interaction_module.submit_feedback

    def external_write_then_submit(conn_arg, registry_arg, **kwargs):
        other = connect(Path(db_path))
        try:
            real_submit(
                other, load_registry(Profile.COURSE),
                batch_key=kwargs["batch_key"],
                feedback_batch_id="fb-external-other-package",
                answers=[{"issue_id": issue_id, "category": "CO-DAILY"}])
        finally:
            other.close()
        return real_submit(conn_arg, registry_arg, **kwargs)

    monkeypatch.setattr(chat_module, "submit_feedback",
                        external_write_then_submit)
    client = _FakeClient([{
        "answers": [{"issue_id": issue_id, "category": "CO-FOOD"}],
    }])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-1", max_rounds=1,
        read_line=_QueueIO(["这笔算伙食"]).read,
        confirm_fn=lambda *a, **k: True,
        echo=lambda line: lines.append(line))

    assert len(result["submissions"]) == 1
    rec = result["submissions"][0]
    assert rec["reconciled_after_error"] is True
    assert rec["answered"] == []  # 外部 fb-external 的 resolved 不计入本包
    assert rec["no_progress"] == []
    assert rec["closed"] is False
    assert rec["unapplied_answer_issue_ids"] == [issue_id]
    assert any("数据库未检测到本 feedback_batch_id 的生效写入（首条前拒绝）" in line
               for line in lines)
    assert conn.execute("SELECT status FROM issue WHERE issue_id=?",
                        (issue_id,)).fetchone()[0] == "resolved"


def test_chat_r01d_closed_then_resume_value_error_distinguished(
        conn, course_registry, monkeypatch):
    item = _setup_unknown_batch(conn, course_registry)

    def fail_resume(*args, **kwargs):
        raise ValueError("resume_pipeline_failed_secret_detail")

    monkeypatch.setattr(interaction_module, "_resume_batch_if_awaiting",
                        fail_resume)
    client = _FakeClient([{
        "answers": [{"issue_id": item["issue_id"], "category": "CO-FOOD"}],
    }])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-1", max_rounds=1,
        read_line=_QueueIO(["这笔算伙食"]).read,
        confirm_fn=lambda *a, **k: True,
        echo=lambda line: lines.append(line))

    assert len(result["submissions"]) == 1
    rec = result["submissions"][0]
    assert rec["reconciled_after_error"] is True and rec["closed"] is True
    assert rec["reconcile_status"] == "ok" and rec["exception_type"] == "ValueError"
    assert rec["answered"] == [{"issue_id": item["issue_id"], "result": "resolved"}]
    assert rec["unapplied_answer_issue_ids"] == []
    assert isinstance(rec["batch_stage_after_error"], str)
    assert "resume" not in rec
    assert "resume_pipeline_failed_secret_detail" not in json.dumps(rec)
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='feedback_batch_closed'"
        " AND json_extract(decision,'$.feedback_batch_id')=?",
        (rec["feedback_batch_id"],)).fetchone()[0] == 1
    assert conn.execute("SELECT status FROM issue WHERE issue_id=?",
                        (item["issue_id"],)).fetchone()[0] == "resolved"
    joined = "\n".join(lines)
    assert "反馈内容已应用并关闭，但批次恢复未完成" in joined
    assert "部分已应用" not in joined and "首条前拒绝" not in joined


@pytest.mark.parametrize("case,expected_hint", [
    ("link_only", "本命令不直接接收文字答案"),
    ("open_only", "待投递／待后续投递处理"),
])
def test_chat_r03_no_answerable_stops_zero_rounds_without_io(
        conn, course_registry, case, expected_hint):
    item = _setup_unknown_batch(conn, course_registry)
    if case == "link_only":
        conn.execute("UPDATE issue SET issue_type='link_ambiguous' WHERE issue_id=?",
                     (item["issue_id"],))
    else:
        conn.execute("UPDATE issue SET status='open' WHERE issue_id=?",
                     (item["issue_id"],))
    before_count = conn.execute(
        "SELECT no_progress_count FROM issue WHERE issue_id=?",
        (item["issue_id"],)).fetchone()[0]

    def forbidden_read(prompt_text):
        raise AssertionError("不应读取用户输入")

    client = _FakeClient([])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-1",
        read_line=forbidden_read,
        confirm_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应确认")),
        echo=lambda line: lines.append(line))

    assert result["stopped_reason"] == "no_open_questions"
    assert result["rounds_used"] == 0
    assert result["submissions"] == []
    assert client.calls == []
    assert expected_hint in "\n".join(lines)
    assert "不读取输入、不调用模型" in "\n".join(lines)
    assert conn.execute("SELECT no_progress_count FROM issue WHERE issue_id=?",
                        (item["issue_id"],)).fetchone()[0] == before_count
    assert _guard_audit_count(conn) == 0


@pytest.mark.parametrize("payload,expected_code", [
    ({"answers": [{"issue_id": "iss-1", "category": "CO-FOOD"} for _ in range(101)]},
     "llm_feedback_extract_invalid"),
    ({"answers": {"issue_id": "iss-1"}}, "llm_feedback_extract_invalid"),
    ({"answers": ["not-an-object"]}, "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "category": ["CO-FOOD"]}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "category": {"id": "CO-FOOD"}}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "amount_minor": [[100]]}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "category": "CO-FOOD",
                   "extra": [[{"nested": "deep"}]]}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "amount_minor": True}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "amount_minor": 12.5}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "amount_minor": "12"}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-open-not-candidate", "category": "CO-FOOD"}]},
     "llm_feedback_unknown_issue"),
    ({"answers": [{"issue_id": "i" * 201, "category": "CO-FOOD"}]},
     "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "category": "CO-FOOD",
                   "confirmed": True}]}, "llm_feedback_extract_invalid"),
    ({"answers": [{"issue_id": "iss-1", "category": "CO-FOOD",
                   "status": "resolved", "sql": "UPDATE issue SET status='resolved'"}]},
     "llm_feedback_extract_invalid"),
])
def test_extract_adversarial_shapes_rejected_with_single_llm_call(
        payload, expected_code, course_registry):
    client = _FakeClient([payload])
    with pytest.raises(LLMError) as caught:
        extract_feedback_answers(
            items=_items(), user_text="第 1 笔按这个处理",
            registry=course_registry, client=client)
    assert expected_code in str(caught.value)
    assert len(client.calls) == 1


@pytest.mark.parametrize("empty_text", ["", "   \n\t "])
def test_extract_empty_items_precedes_user_text_validation(
        empty_text, course_registry):
    client = _FakeClient([])
    assert extract_feedback_answers(
        items=[], user_text=empty_text, registry=course_registry,
        client=client) == []
    assert client.calls == []


def test_chat_adversarial_outputs_and_exceptions_never_leak_or_write(
        conn, course_registry):
    item = _setup_unknown_batch(conn, course_registry)
    _insert_test_issue(conn, "iss-open-adversarial-target", "classification",
                       status="open", batch_key="b-chat-1", delivered=True,
                       scope=item["scope"])
    secret = "SYNTHETIC-SECRET-MARKER-9f83"
    responses = [
        {"answers": [{"issue_id": item["issue_id"], "category": "CO-FOOD",
                      "sql": secret}]},
        {"answers": [{"issue_id": "iss-open-adversarial-target",
                      "category": "CO-FOOD"}]},
        {"answers": [{"issue_id": secret, "category": "CO-FOOD"}]},
        {"answers": [{"issue_id": item["issue_id"], "amount_minor": [secret]}]},
        LLMTransportError(f"transport failed: {secret}"),
        LLMResponseError(f"bad model json {secret}"),
    ]
    client = _FakeClient(responses)
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-1",
        max_rounds=len(responses),
        read_line=_QueueIO(["回答"] * len(responses)).read,
        confirm_fn=lambda *a, **k: True, echo=lambda line: lines.append(line))

    assert result["submissions"] == []
    assert len(client.calls) == len(responses)
    assert secret not in "\n".join(lines)
    assert secret not in json.dumps(result, ensure_ascii=False)
    assert conn.execute("SELECT status FROM issue WHERE issue_id=?",
                        (item["issue_id"],)).fetchone()[0] == "pending"
    assert conn.execute("SELECT no_progress_count FROM issue WHERE issue_id=?",
                        (item["issue_id"],)).fetchone()[0] == 0
    assert _guard_audit_count(conn) == 0


def test_personal_profile_chat_category_whitelist_precedent_and_fallback(
        tmp_path, course_registry, personal_registry):
    conn = connect(tmp_path / "personal-chat.db")
    migrate(conn)
    try:
        item = _setup_unknown_batch(conn, personal_registry, batch_key="b-pe")
        client = _FakeClient([{
            "answers": [{"issue_id": item["issue_id"], "category": "PE-FOOD",
                         "precedent_scope": "scenario"}],
        }])
        lines: list[str] = []
        result = run_interaction_chat(
            conn, personal_registry, client=client, batch_key="b-pe",
            read_line=_QueueIO(["以后这家都算个人伙食"]).read,
            confirm_fn=lambda *a, **k: True, echo=lambda line: lines.append(line))
        assert result["submissions"] and result["submissions"][0].get("answered") == [
            {"issue_id": item["issue_id"], "result": "resolved"}]
        system_prompt = client.calls[0]["messages"][0]["content"]
        for cid in personal_registry.categories:
            assert cid in system_prompt
        course_only = sorted(set(course_registry.categories)
                             - set(personal_registry.categories))
        assert course_only and all(cid not in system_prompt for cid in course_only)
        assert conn.execute("SELECT category_id FROM economic_event").fetchone()[0] == "PE-FOOD"
        prec = conn.execute("SELECT profile, target_category_id FROM classification_precedent").fetchone()
        assert prec is not None and prec["profile"] == "personal"
        assert prec["target_category_id"] == "PE-FOOD"

        bad_client = _FakeClient([{
            "answers": [{"issue_id": "iss-any", "category": course_only[0]}],
        }])
        with pytest.raises(LLMError, match="llm_feedback_unknown_category"):
            extract_feedback_answers(
                items=[{"issue_id": "iss-any", "issue_type": "classification"}],
                user_text="用课程版独有类目", registry=personal_registry,
                client=bad_client)
    finally:
        conn.close()

    # D001：无进展达到上限的分类兜底在 course / personal 下严格分离。
    for profile, registry, expected_target in (
            (Profile.COURSE, course_registry, "SYS-UNCLASSIFIED-EXPENSE"),
            (Profile.PERSONAL, personal_registry, "PE-RESERVE")):
        c = connect(tmp_path / f"fallback-{profile.value}.db")
        migrate(c)
        try:
            _setup_unknown_batch(c, registry, batch_key=f"b-fb-{profile.value}")
            for idx in range(3):
                submit_feedback(c, registry,
                                batch_key=f"b-fb-{profile.value}",
                                feedback_batch_id=f"fb-{profile.value}-{idx}",
                                answers=[])
            event = c.execute(
                "SELECT category_id, classification_status, status FROM economic_event"
            ).fetchone()
            assert event["category_id"] == expected_target
            assert event["classification_status"] == "provisional"
            assert event["status"] == "posted"
        finally:
            c.close()



# ---------------- R2-01：非 ValueError 受控异常对账与对账不可用收口 ----------------

from bookkeeper.services.locks import LockBusy  # noqa: E402


def test_chat_r2_01_second_answer_sqlite_error_reconciles_partial_application(
        conn, course_registry, monkeypatch):
    first, second = _setup_two_issues(conn, course_registry)
    real_answer = interaction_module.answer_issue

    def fail_second_with_db_error(conn_arg, registry_arg, issue_id, **kwargs):
        if issue_id == second:
            raise sqlite3.OperationalError(
                "simulated database is locked SECRET_LOCK_TOKEN")
        return real_answer(conn_arg, registry_arg, issue_id, **kwargs)

    monkeypatch.setattr(interaction_module, "answer_issue",
                        fail_second_with_db_error)
    client = _FakeClient([{
        "answers": [{"issue_id": first, "category": "CO-FOOD"},
                    {"issue_id": second, "category": "CO-DAILY"}],
    }])
    io = _QueueIO(["两笔分别伙食日用", "退出"], confirms=[True])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-two",
        read_line=io.read, confirm_fn=io.confirm,
        echo=lambda line: lines.append(line))

    assert result["stopped_reason"] == "user_exit"
    assert len(result["submissions"]) == 1
    rec = result["submissions"][0]
    assert rec["reconciled_after_error"] is True
    assert rec["reconcile_status"] == "ok"
    assert rec["exception_type"] == "OperationalError"
    assert rec["error"] == "submit_feedback_db_error"
    assert rec["answered"] == [{"issue_id": first, "result": "resolved"}]
    assert rec["no_progress"] == []
    assert rec["closed"] is False
    assert rec["unapplied_answer_issue_ids"] == [second]
    assert isinstance(rec["batch_stage_after_error"], str)

    states = {r["issue_id"]: r for r in conn.execute(
        "SELECT issue_id, status, no_progress_count FROM issue").fetchall()}
    assert states[first]["status"] == "resolved"
    assert states[second]["status"] == "pending"
    assert states[second]["no_progress_count"] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='feedback_batch_closed'"
        " AND json_extract(decision,'$.feedback_batch_id')=?",
        (rec["feedback_batch_id"],)).fetchone()[0] == 0

    joined = "\n".join(lines)
    dumped = json.dumps(result, ensure_ascii=False)
    assert "部分已应用" in joined
    for secret in ("simulated database is locked", "SECRET_LOCK_TOKEN"):
        assert secret not in joined
        assert secret not in dumped


@pytest.mark.parametrize("exc_factory,expected_error,expected_type", [
    (lambda: sqlite3.OperationalError("locked db /private/db-path secret-db"),
     "submit_feedback_db_error", "OperationalError"),
    (lambda: OSError("disk path secret /private/x"),
     "submit_feedback_io_or_lock_error", "OSError"),
    (lambda: LockBusy("lock file /private/lock secret"),
     "submit_feedback_io_or_lock_error", "LockBusy"),
])
def test_chat_r2_01_second_answer_non_value_errors_reconcile_without_leak(
        conn, course_registry, monkeypatch, exc_factory, expected_error,
        expected_type):
    first, second = _setup_two_issues(conn, course_registry)
    real_answer = interaction_module.answer_issue

    def fail_second(conn_arg, registry_arg, issue_id, **kwargs):
        if issue_id == second:
            raise exc_factory()
        return real_answer(conn_arg, registry_arg, issue_id, **kwargs)

    monkeypatch.setattr(interaction_module, "answer_issue", fail_second)
    client = _FakeClient([{
        "answers": [{"issue_id": first, "category": "CO-FOOD"},
                    {"issue_id": second, "category": "CO-DAILY"}],
    }])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-two",
        read_line=_QueueIO(["两笔分别伙食日用", "退出"]).read,
        confirm_fn=lambda *a, **k: True, echo=lambda line: lines.append(line))

    assert len(result["submissions"]) == 1
    rec = result["submissions"][0]
    assert rec["reconciled_after_error"] is True
    assert rec["reconcile_status"] == "ok"
    assert rec["error"] == expected_error
    assert rec["exception_type"] == expected_type
    assert rec["answered"] == [{"issue_id": first, "result": "resolved"}]
    assert rec["closed"] is False
    assert rec["unapplied_answer_issue_ids"] == [second]
    states = {r["issue_id"]: r for r in conn.execute(
        "SELECT issue_id, status, no_progress_count FROM issue").fetchall()}
    assert states[first]["status"] == "resolved"
    assert states[second]["status"] == "pending"
    assert states[second]["no_progress_count"] == 0
    joined = "\n".join(lines)
    dumped = json.dumps(result, ensure_ascii=False)
    assert "部分已应用" in joined
    for secret in ("/private/", "secret-db", "disk path secret", "lock file"):
        assert secret not in joined
        assert secret not in dumped


@pytest.mark.parametrize("exc_factory,expected_error,expected_type", [
    (lambda: OSError("resume disk path /private/resume-secret"),
     "submit_feedback_io_or_lock_error", "OSError"),
    (lambda: LockBusy("resume lock /private/resume-lock-secret"),
     "submit_feedback_io_or_lock_error", "LockBusy"),
    (lambda: sqlite3.OperationalError("resume db locked /private/resume-db"),
     "submit_feedback_db_error", "OperationalError"),
])
def test_chat_r2_01_resume_stage_non_value_errors_closed_distinguished(
        conn, course_registry, monkeypatch, exc_factory, expected_error,
        expected_type):
    item = _setup_unknown_batch(conn, course_registry)

    def fail_resume(*args, **kwargs):
        raise exc_factory()

    monkeypatch.setattr(interaction_module, "_resume_batch_if_awaiting",
                        fail_resume)
    client = _FakeClient([{
        "answers": [{"issue_id": item["issue_id"], "category": "CO-FOOD"}],
    }])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-1", max_rounds=1,
        read_line=_QueueIO(["这笔算伙食"]).read,
        confirm_fn=lambda *a, **k: True,
        echo=lambda line: lines.append(line))

    assert len(result["submissions"]) == 1
    rec = result["submissions"][0]
    assert rec["reconciled_after_error"] is True
    assert rec["reconcile_status"] == "ok"
    assert rec["closed"] is True
    assert rec["exception_type"] == expected_type
    assert rec["error"] == expected_error
    joined = "\n".join(lines)
    dumped = json.dumps(result, ensure_ascii=False)
    assert "反馈内容已应用并关闭，但批次恢复未完成" in joined
    for secret in ("/private/resume-", "disk path", "resume db locked"):
        assert secret not in joined
        assert secret not in dumped


def test_chat_r2_01_reconcile_unavailable_marks_unknown_and_stops_immediately(
        conn, course_registry, monkeypatch):
    first, second = _setup_two_issues(conn, course_registry)
    real_submit = chat_module.submit_feedback
    real_build_pack = chat_module.build_interaction_pack
    submit_ids = []
    pack_calls = []

    def partial_write_then_raise(conn_arg, registry_arg, **kwargs):
        submit_ids.append(kwargs["feedback_batch_id"])
        # 用同一 feedback_batch_id 先真实提交第 1 条答案，制造真实已落库事实
        real_submit(conn_arg, registry_arg, batch_key=kwargs["batch_key"],
                    feedback_batch_id=kwargs["feedback_batch_id"],
                    answers=kwargs["answers"][:1])
        raise sqlite3.OperationalError("submit failed /private/secret-submit")

    def fail_reconcile(*args, **kwargs):
        raise sqlite3.OperationalError("reconcile query locked SECRET_RECONCILE")

    def counting_build_pack(*args, **kwargs):
        pack_calls.append(1)
        if len(pack_calls) > 1:
            raise AssertionError("对账不可用后不应再次循环查询 build_interaction_pack")
        return real_build_pack(*args, **kwargs)

    monkeypatch.setattr(chat_module, "submit_feedback",
                        partial_write_then_raise)
    monkeypatch.setattr(chat_module, "_reconcile_failed_submission",
                        fail_reconcile)
    monkeypatch.setattr(chat_module, "build_interaction_pack",
                        counting_build_pack)

    client = _FakeClient([{
        "answers": [{"issue_id": first, "category": "CO-FOOD"},
                    {"issue_id": second, "category": "CO-DAILY"}],
    }])
    lines: list[str] = []
    result = run_interaction_chat(
        conn, course_registry, client=client, batch_key="b-chat-two",
        read_line=_QueueIO(["两笔分别伙食日用"]).read,
        confirm_fn=lambda *a, **k: True, echo=lambda line: lines.append(line))

    assert result["stopped_reason"] == "db_error"
    assert len(result["submissions"]) == 1
    rec = result["submissions"][-1]
    assert rec["reconciled_after_error"] is True
    assert rec["reconcile_status"] == "unavailable"
    assert rec["answered"] is None
    assert rec["no_progress"] is None
    assert rec["closed"] is None
    assert rec["unapplied_answer_issue_ids"] is None
    assert rec["batch_stage_after_error"] is None
    assert rec["batch_key"] == "b-chat-two"
    assert rec["feedback_batch_id"] == submit_ids[0]
    assert rec["error"] == "submit_feedback_reconcile_unavailable"
    assert rec["exception_type"] == "OperationalError"
    assert len(pack_calls) == 1

    joined = "\n".join(lines)
    dumped = json.dumps(result, ensure_ascii=False)
    assert "无法确认" in joined
    assert "不等于零写入" in joined
    assert "盲目重放" in joined
    assert "首条前拒绝" not in joined
    assert "部分已应用" not in joined
    for secret in ("reconcile query locked", "SECRET_RECONCILE",
                   "submit failed /private/secret-submit", "/private/"):
        assert secret not in joined
        assert secret not in dumped

    # 直接查原 SQLite 连接验证真实已落库记录未被删除或回滚
    assert _guard_audit_count(conn, rec["feedback_batch_id"]) == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM audit_record WHERE action='feedback_batch_closed'"
        " AND json_extract(decision,'$.feedback_batch_id')=?",
        (rec["feedback_batch_id"],)).fetchone()[0] == 1


@pytest.mark.parametrize("exc,expected_error", [
    (sqlite3.OperationalError("locked /private/secret-path.db"),
     "chat_db_or_io_unavailable"),
    (OSError("I/O error /private/secret-path"),
     "chat_db_or_io_unavailable"),
    (LockBusy("lock busy /private/secret-path.lock"),
     "chat_db_or_io_unavailable"),
    (ValueError("batch_missing_value_error"), "batch_missing_value_error"),
])
def test_cli_issues_chat_non_value_error_sanitized_exit(
        tmp_path, monkeypatch, exc, expected_error):
    db_path = tmp_path / "cli-r2-01.db"
    setup_conn = connect(db_path)
    migrate(setup_conn)
    setup_conn.close()
    cfg = _write_llm_config(tmp_path)

    def raise_from_chat(*args, **kwargs):
        raise exc

    monkeypatch.setattr(chat_module, "run_interaction_chat", raise_from_chat)
    completed = CliRunner().invoke(app, [
        "issues", "chat", "--db", str(db_path), "--llm-config", str(cfg),
    ])
    assert completed.exit_code == 2
    payload = json.loads(completed.stdout)
    assert payload["status"] == "error"
    assert payload["error"] == expected_error
    combined = completed.stdout + completed.stderr
    assert "/private/secret-path" not in combined
    assert "Traceback" not in combined
    assert "cli-chat-secret-key" not in combined
