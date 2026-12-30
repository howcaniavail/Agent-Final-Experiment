"""真实灵光 CLI 适配器隔离合成测试（M7，全部 fake runner，零网络）。"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import uuid
from pathlib import Path

import pytest

from bookkeeper.adapters.base import (
    AdapterError,
    QueryIntent,
    QueryReference,
    SubmissionReceipt,
)
from bookkeeper.adapters.lingguang_cli import (
    ENVELOPE_FORMAT_VERSION,
    RANGE_BASIS_NOTE,
    TEMPLATE_VERSION,
    LingguangCliPaymentAdapter,
)
from bookkeeper.services import query as query_service
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.capture import get_or_create_capture
from bookkeeper.services.parsers.lingguang_payment import parse

R_START = "2026-12-01"
R_END = "2026-12-08"
SECRET_COOKIE = "SECRET-COOKIE-VALUE-abcdef123456"
SECRET_TOKEN = "SECRET-TOKEN-987654321"


class FakeRunner:
    """可编程 fake runner：记录全部 argv，按队列返回结果或抛异常。"""

    def __init__(self):
        self.queue = []
        self.calls: list[list[str]] = []
        self.timeouts: list[float] = []

    def push_result(self, returncode=0, payload=None, *, stdout=None, stderr=""):
        if stdout is None:
            stdout = json.dumps(payload, ensure_ascii=False) if payload is not None else ""
        self.queue.append(("result", subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=stderr)))

    def push_exception(self, exc: Exception):
        self.queue.append(("exc", exc))

    def run(self, argv: list[str], *, timeout: float):
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        assert isinstance(argv, list)
        if not self.queue:
            raise AssertionError(f"unexpected CLI call: {argv[:2]}")
        kind, value = self.queue.pop(0)
        if kind == "exc":
            raise value
        return value

    @property
    def ask_calls(self):
        return [c for c in self.calls if len(c) > 1 and c[1] == "ask"]

    @property
    def answer_calls(self):
        return [c for c in self.calls if len(c) > 1 and c[1] == "answer"]


def make_intent(**kw) -> QueryIntent:
    base = dict(
        source_id="alipay_lingguang",
        account_id="synthetic-alipay-alias",
        batch_key="synthetic-batch-1",
        range_start=R_START,
        range_end=R_END,
        local_uuid="synth-local-0001",
        request_hash=hashlib.sha256(b"synth-req-1").hexdigest(),
    )
    base.update(kw)
    return QueryIntent(**base)


def make_adapter(tmp_path, runner, **kw):
    sidecar = kw.pop("sidecar_dir", tmp_path / "sidecar")
    return LingguangCliPaymentAdapter(
        sidecar_dir=sidecar, runner=runner, **kw)


def normal_answer_payload(text: str, query_id="SYNTH-QID-1"):
    return {
        "status": "done",
        "session_id": None,
        "query_id": query_id,
        "text": text,
        "tools": ["合成工具-账单目录"],
        "warnings": [],
    }


SIMPLE_BODY = (
    f"查询区间: [{R_START}, {R_END})\n"
    "| tx_id | merchant | product | paid_at | paid_amount | consumption_kind | merchant_order_no |\n"
    "| --- | --- | --- | --- | --- | --- | --- |\n"
    "| SYNTH-TX-9 | 合成商户九 | 合成商品九 | 2026-12-02T10:00:00+08:00 | 8.80 | ordinary_consumption | SYNTH-MO-9 |\n"
    "明细笔数: 1\n"
    "支出合计: 8.80\n"
)


def sidecar_files(sidecar_dir: Path):
    return [p for p in sidecar_dir.iterdir() if not p.name.startswith(".")]


# ---------------- 1. 正常提交、取答、命令形态与信封 ----------------

def test_protocol_and_distinct_names_from_mock():
    assert LingguangCliPaymentAdapter.__name__ != "MockLingguangAdapter"
    for method in ("submit", "get_answer", "recover_by_local_uuid"):
        assert callable(getattr(LingguangCliPaymentAdapter, method))


def test_normal_submit_and_get_answer_command_shapes_and_envelope(tmp_path):
    runner = FakeRunner()
    runner.push_result(0, {"status": "submitted", "session_id": None,
                           "query_id": "SYNTH-QID-1"})
    runner.push_result(0, {**normal_answer_payload(SIMPLE_BODY),
                           "session_id": None})
    adapter = make_adapter(tmp_path, runner)
    intent = make_intent()

    receipt = adapter.submit(intent)
    assert isinstance(receipt, SubmissionReceipt)
    assert receipt.query_id == "SYNTH-QID-1"

    assert len(runner.ask_calls) == 1
    ask_argv = runner.ask_calls[0]
    assert ask_argv[0] == "lingguang" and ask_argv[1] == "ask"
    assert "--wait" not in ask_argv
    assert ask_argv[-1] == "--json"
    assert ask_argv[-3] == "--session"
    sid = ask_argv[-2]
    assert uuid.UUID(sid).version == 4
    prompt = ask_argv[2]
    assert TEMPLATE_VERSION in prompt and R_START in prompt and R_END in prompt
    for col in ("tx_id", "merchant", "product", "paid_at", "paid_amount",
                "consumption_kind", "merchant_order_no"):
        assert col in prompt

    ref = QueryReference(local_uuid=intent.local_uuid, query_id=receipt.query_id)
    raw = adapter.get_answer(ref)
    assert len(runner.answer_calls) == 1
    assert runner.answer_calls[0] == [
        "lingguang", "answer", "SYNTH-QID-1",
        "--session", sid, "--wait", "45", "--json",
    ]
    assert raw.capture_id == intent.local_uuid
    assert raw.query_id == "SYNTH-QID-1"
    assert raw.local_uuid == intent.local_uuid
    assert raw.observed_range_start == R_START and raw.observed_range_end == R_END
    assert raw.source_record_count is None and raw.source_total_minor is None
    assert raw.tool_trace == ["合成工具-账单目录"]
    assert raw.warnings == []

    env = json.loads(raw.raw_bytes.decode("utf-8"))
    assert raw.raw_bytes == json.dumps(
        env, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    assert env["format_version"] == ENVELOPE_FORMAT_VERSION
    assert env["request"]["range_start"] == R_START
    assert env["request"]["range_end"] == R_END
    assert env["request"]["request_hash"] == intent.request_hash
    assert env["request"]["account_id"] == intent.account_id
    assert env["request"]["template_version"] == TEMPLATE_VERSION
    assert env["text"] == SIMPLE_BODY
    assert env["tools"] == ["合成工具-账单目录"]
    assert env["session_id"] == sid and env["query_id"] == "SYNTH-QID-1"
    assert env["range_basis"] == "request_echo_only"
    assert env["range_confirmation_note"] == RANGE_BASIS_NOTE

    # 信封直接进入真实解析器可完成端到端勾稽
    parsed = parse(raw.raw_bytes, platform="alipay_lingguang", account=intent.account_id)
    assert parsed.declared_count == 1 and parsed.source_total_minor == 880


def test_submitted_status_accepted_variant_and_custom_wait(tmp_path):
    runner = FakeRunner()
    runner.push_result(0, {"status": "accepted", "query_id": "SYNTH-QID-ACC"})
    adapter = make_adapter(tmp_path, runner, get_answer_wait_seconds=50)
    receipt = adapter.submit(make_intent())
    assert receipt.query_id == "SYNTH-QID-ACC"

    runner.push_result(0, {**normal_answer_payload(SIMPLE_BODY)})
    adapter.get_answer(QueryReference("synth-local-0001", "SYNTH-QID-ACC"))
    assert runner.answer_calls[0][-3:] == ["--wait", "50", "--json"]


# ---------------- 2. 同一 local_uuid 重入与请求哈希 ----------------

def test_same_local_uuid_reentry_no_reask_across_instances(tmp_path):
    runner1 = FakeRunner()
    runner1.push_result(0, {"status": "submitted", "query_id": "SYNTH-QID-1"})
    a1 = make_adapter(tmp_path, runner1)
    r1 = a1.submit(make_intent())

    runner2 = FakeRunner()
    a2 = make_adapter(tmp_path, runner2)
    r2 = a2.submit(make_intent())
    assert r1.query_id == r2.query_id == "SYNTH-QID-1"
    assert len(runner1.ask_calls) == 1 and len(runner2.ask_calls) == 0

    # 请求哈希变化确定性失败，且不调用 CLI
    runner3 = FakeRunner()
    a3 = make_adapter(tmp_path, runner3)
    with pytest.raises(AdapterError) as ei:
        a3.submit(make_intent(request_hash="f" * 64))
    assert ei.value.retryable is False
    assert len(runner3.calls) == 0 and len(runner1.ask_calls) == 1


# ---------------- 3. 进程重启 sidecar 恢复与 recover 限制 ----------------

def _prepare_db_query(conn, batch):
    get_or_create_batch(conn, batch, "weekly")
    cid, _ = get_or_create_capture(
        conn, batch_key=batch, source_id="alipay_lingguang",
        account_id="synth-acc", range_start=R_START, range_end=R_END,
        capture_purpose="scheduled",
        parser_version="lingguang-payment-text-1.0")
    return query_service.prepare_query(
        conn, capture_id=cid, batch_key=batch,
        source_id="alipay_lingguang", account_id="synth-acc",
        range_start=R_START, range_end=R_END)


def test_dispatched_unknown_with_query_id_recovers_and_fetches_original_via_query_py(
        conn, tmp_path):
    local_uuid = _prepare_db_query(conn, "batch-1")

    runner1 = FakeRunner()
    runner1.push_result(0, {"status": "dispatched_unknown",
                            "query_id": "SYNTH-QID-UNKNOWN-1",
                            "session_id": None})
    a1 = make_adapter(tmp_path, runner1)

    # submit_query 捕获 AdapterError(unknown) → submission_unknown，未重复 ask
    status = query_service.submit_query(conn, a1, local_uuid)
    assert status == "submission_unknown"
    assert len(runner1.ask_calls) == 1

    # 新实例模拟进程重启：recover 仅凭 sidecar 找回原 query_id（0 次网络调用）
    runner2 = FakeRunner()
    a2 = make_adapter(tmp_path, runner2)
    recovered = a2.recover_by_local_uuid(local_uuid)
    assert recovered == QueryReference(local_uuid, "SYNTH-QID-UNKNOWN-1")
    assert runner2.calls == []

    status_after_recover = query_service.recover_submission(conn, a2, local_uuid)
    assert status_after_recover == "submitted"
    assert len(runner2.calls) == 0  # recover 本身不访问上游

    runner2.push_result(0, {**normal_answer_payload(SIMPLE_BODY)})
    from bookkeeper.evidence.store import EvidenceStore
    store = EvidenceStore(tmp_path / "evidence-store")
    cid = conn.execute("SELECT capture_id FROM external_query WHERE local_uuid=?",
                       (local_uuid,)).fetchone()["capture_id"]

    def save_evidence(raw_capture):
        return store.save(
            conn, capture_id=cid, source_id="alipay_lingguang",
            account_id="synth-acc", batch_key="batch-1",
            range_start=R_START, range_end=R_END,
            parser_version="lingguang-payment-text-1.0",
            raw_bytes=raw_capture.raw_bytes)

    st, raw = query_service.get_answer(conn, a2, local_uuid, save_evidence=save_evidence)
    assert st == "answered" and raw is not None
    assert len(runner1.ask_calls) == 1 and len(runner2.ask_calls) == 0
    assert len(runner2.answer_calls) == 1
    assert runner2.answer_calls[0][2] == "SYNTH-QID-UNKNOWN-1"
    sid = runner1.ask_calls[0][-2]
    assert runner2.answer_calls[0][4] == sid  # 始终显式带持久化 session_id


def test_recover_unknown_or_missing_query_id_returns_none_without_network(tmp_path):
    runner = FakeRunner()
    adapter = make_adapter(tmp_path, runner)
    assert adapter.recover_by_local_uuid("does-not-exist") is None
    assert runner.calls == []

    # 已持久化但 ask 超时未返回 query_id：recover 返回 None，且绝不重新 ask
    runner.push_exception(subprocess.TimeoutExpired(cmd=["lingguang"], timeout=120))
    with pytest.raises(AdapterError):
        adapter.submit(make_intent())
    assert adapter.recover_by_local_uuid("synth-local-0001") is None
    assert len(runner.ask_calls) == 1


# ---------------- 4. dispatched_unknown / 超时 / 传输异常均不二次 ask ----------------

@pytest.mark.parametrize("scenario", ["dispatched_unknown_no_qid", "timeout", "timeout_error", "transport_error"])
def test_uncertain_submit_failures_never_reask(tmp_path, scenario):
    runner = FakeRunner()
    if scenario == "dispatched_unknown_no_qid":
        runner.push_result(0, {"status": "dispatched_unknown"})
    elif scenario == "timeout":
        runner.push_exception(subprocess.TimeoutExpired(
            cmd=["lingguang"], timeout=120))
    elif scenario == "timeout_error":
        runner.push_exception(TimeoutError(f"socket timeout {SECRET_TOKEN}"))
    else:
        runner.push_exception(ConnectionError(f"reset Cookie={SECRET_COOKIE}"))

    adapter = make_adapter(tmp_path, runner)
    for attempt in range(2):
        with pytest.raises(AdapterError) as ei:
            adapter.submit(make_intent())
        err = ei.value
        assert err.submission_certainty == "unknown"
        assert err.retryable is True
        assert err.failure_scope == "source_range"
        assert SECRET_COOKIE not in str(err) and SECRET_TOKEN not in str(err)

    # 重启后再次 submit 也绝不重新 ask
    adapter2 = make_adapter(tmp_path, FakeRunner())
    with pytest.raises(AdapterError):
        adapter2.submit(make_intent())
    assert len(runner.ask_calls) == 1


# ---------------- 5/6. 业务状态与异常映射、退出码 0 非成功 ----------------

def test_get_answer_pending_and_exit0_not_done(tmp_path):
    runner = FakeRunner()
    runner.push_result(0, {"status": "submitted", "query_id": "SYNTH-QID-1"})
    adapter = make_adapter(tmp_path, runner)
    adapter.submit(make_intent())
    ref = QueryReference("synth-local-0001", "SYNTH-QID-1")

    runner.push_result(0, {"status": "pending", "session_id": "s",
                           "query_id": "SYNTH-QID-1", "text": "", "warnings": []})
    with pytest.raises(AdapterError) as ei:
        adapter.get_answer(ref)
    assert ei.value.retryable is True
    assert ei.value.submission_certainty == "dispatched"

    # 单次 get_answer 只调用一次 CLI，无内部高频轮询
    assert len(runner.answer_calls) == 1
    assert len(runner.ask_calls) == 1


@pytest.mark.parametrize("payload", [
    {"status": "weird_new_status", "text": "x"},
    {"text": "missing status"},
    {"status": "done", "text": 123},
])
def test_get_answer_unknown_or_invalid_status_conservative_stop(tmp_path, payload):
    runner = FakeRunner()
    runner.push_result(0, {"status": "submitted", "query_id": "QID-1"})
    adapter = make_adapter(tmp_path, runner)
    adapter.submit(make_intent())
    runner.push_result(0, payload)
    with pytest.raises(AdapterError) as ei:
        adapter.get_answer(QueryReference("synth-local-0001", "QID-1"))
    assert ei.value.retryable is False
    assert len(runner.ask_calls) == 1 and len(runner.answer_calls) == 1


def test_awaiting_confirmation_stops_to_manual_without_reask(conn, tmp_path):
    local_uuid = _prepare_db_query(conn, "batch-awa")
    runner = FakeRunner()
    runner.push_result(0, {"status": "submitted", "query_id": "QID-AWA"})
    adapter = make_adapter(tmp_path, runner)
    assert query_service.submit_query(conn, adapter, local_uuid) == "submitted"

    runner.push_result(0, {"status": "awaiting_confirmation",
                           "query_id": "QID-AWA", "text": "", "warnings": []})
    st, _ = query_service.get_answer(conn, adapter, local_uuid,
                                     save_evidence=lambda r: "ev")
    assert st == "failed"  # 保守落终态转人工补证，不自动死循环、不重新 ask
    assert len(runner.ask_calls) == 1 and len(runner.answer_calls) == 1
    qrow = conn.execute("SELECT * FROM external_query WHERE local_uuid=?",
                        (local_uuid,)).fetchone()
    assert qrow["query_id"] == "QID-AWA"  # 原 query_id 保留供人工使用


def test_get_answer_dispatched_unknown_defensive_no_reask(tmp_path):
    runner = FakeRunner()
    runner.push_result(0, {"status": "submitted", "query_id": "QID-DU"})
    adapter = make_adapter(tmp_path, runner)
    adapter.submit(make_intent())
    runner.push_result(0, {"status": "dispatched_unknown"})
    with pytest.raises(AdapterError) as ei:
        adapter.get_answer(QueryReference("synth-local-0001", "QID-DU"))
    assert ei.value.retryable is True
    assert len(runner.ask_calls) == 1 and len(runner.answer_calls) == 1


def test_auth_rate_limit_nonjson_nonzero_mapping_and_secret_hygiene(tmp_path):
    # submit 明确认证失败：retryable=False，消息不含 stderr 秘密
    r_auth = FakeRunner()
    r_auth.push_result(1, stdout=f"Traceback AuthError: cookie invalid {SECRET_COOKIE}",
                       stderr=f"unauthorized {SECRET_COOKIE}")
    a = make_adapter(tmp_path / "a", r_auth)
    with pytest.raises(AdapterError) as ei:
        a.submit(make_intent())
    assert ei.value.retryable is False
    assert SECRET_COOKIE not in str(ei.value)
    # 同 local_uuid 再次 submit 也不重发
    with pytest.raises(AdapterError):
        a.submit(make_intent())
    assert len(r_auth.ask_calls) == 1

    # submit 非 JSON / 非零退出：绝不武断解释为 not_sent
    for rc, out in [(0, f"not json {SECRET_COOKIE}"), (2, f"boom {SECRET_COOKIE}")]:
        r = FakeRunner()
        r.push_result(rc, stdout=out, stderr=f"err {SECRET_TOKEN}")
        ad = make_adapter(tmp_path / f"nonjson-{rc}", r)
        with pytest.raises(AdapterError) as exc_info:
            ad.submit(make_intent())
        assert exc_info.value.submission_certainty == "unknown"
        assert exc_info.value.retryable is True
        assert SECRET_COOKIE not in str(exc_info.value)
        assert SECRET_TOKEN not in str(exc_info.value)

    # submit 限流：retryable=True，同 local_uuid 不重发
    r_rl = FakeRunner()
    r_rl.push_result(0, {"status": "rate_limited", "error": "RateLimitError 429"})
    ad_rl = make_adapter(tmp_path / "rl", r_rl)
    with pytest.raises(AdapterError) as ei_rl:
        ad_rl.submit(make_intent())
    assert ei_rl.value.retryable is True
    with pytest.raises(AdapterError):
        ad_rl.submit(make_intent())
    assert len(r_rl.ask_calls) == 1

    # get_answer 各失败分支
    def prepared_adapter(subdir):
        rr = FakeRunner()
        rr.push_result(0, {"status": "submitted", "query_id": "QID-G"})
        aa = make_adapter(tmp_path / subdir, rr)
        aa.submit(make_intent())
        return aa, rr

    ref = QueryReference("synth-local-0001", "QID-G")

    aa, rr = prepared_adapter("ga-auth")
    rr.push_result(1, stdout="AuthError cookie expired", stderr=SECRET_COOKIE)
    with pytest.raises(AdapterError) as e1:
        aa.get_answer(ref)
    assert e1.value.retryable is False and SECRET_COOKIE not in str(e1.value)

    aa, rr = prepared_adapter("ga-rl")
    rr.push_result(0, stdout=f'{{"error": "429 rate limit {SECRET_COOKIE}"}}')
    # 非 JSON 或错误字典均不得泄露原文
    with pytest.raises(AdapterError) as e2:
        aa.get_answer(ref)
    assert e2.value.retryable is True and SECRET_COOKIE not in str(e2.value)

    aa, rr = prepared_adapter("ga-nonjson")
    rr.push_result(0, stdout=f"<html>{SECRET_TOKEN}</html>")
    with pytest.raises(AdapterError) as e3:
        aa.get_answer(ref)
    assert e3.value.retryable is True and SECRET_TOKEN not in str(e3.value)

    aa, rr = prepared_adapter("ga-nonzero")
    rr.push_result(7, stdout=f"crash {SECRET_COOKIE}", stderr=SECRET_TOKEN)
    with pytest.raises(AdapterError) as e4:
        aa.get_answer(ref)
    assert e4.value.retryable is True
    assert SECRET_COOKIE not in str(e4.value) and SECRET_TOKEN not in str(e4.value)
    assert "get_answer_nonzero_exit" in str(e4.value)

    aa, rr = prepared_adapter("ga-timeout")
    rr.push_exception(TimeoutError(SECRET_COOKIE))
    with pytest.raises(AdapterError) as e5:
        aa.get_answer(ref)
    assert e5.value.retryable is True and SECRET_COOKIE not in str(e5.value)
    assert len(rr.ask_calls) == 1 and len(rr.answer_calls) == 1


# ---------------- 7. sidecar 原子写入、权限、文件名安全与防泄密 ----------------

def test_sidecar_permissions_sha256_filename_and_no_tmp_leftovers(tmp_path):
    sidecar_dir = tmp_path / "private-sidecar"
    sidecar_dir.mkdir(mode=0o755)
    os.chmod(sidecar_dir, 0o755)

    malicious_uuid = "../../outside/Cookie-SECRET-NAME"
    runner = FakeRunner()
    runner.push_result(0, {"status": "submitted", "query_id": "QID-SAFE"})
    adapter = make_adapter(tmp_path, runner, sidecar_dir=sidecar_dir)
    adapter.submit(make_intent(local_uuid=malicious_uuid))

    mode_dir = stat.S_IMODE(sidecar_dir.stat().st_mode)
    assert mode_dir == 0o700
    files = sidecar_files(sidecar_dir)
    assert len(files) == 1
    fname = files[0].name
    expected_name = hashlib.sha256(malicious_uuid.encode()).hexdigest() + ".json"
    assert fname == expected_name
    assert ".." not in fname and "Cookie" not in fname
    assert not (tmp_path / "outside").exists()
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    assert list(sidecar_dir.glob(".sidecar-*.tmp")) == []


def test_sidecar_atomic_replace_failure_keeps_previous_valid_record(tmp_path, monkeypatch):
    # 先写一条无 query_id 的失败记录（submitting 后失败）
    runner2 = FakeRunner()
    runner2.push_exception(TimeoutError("t"))
    adapter2 = make_adapter(tmp_path, runner2)
    with pytest.raises(AdapterError):
        adapter2.submit(make_intent())

    target = sidecar_files(tmp_path / "sidecar")[0]
    before = target.read_bytes()
    json.loads(before.decode("utf-8"))

    # 模拟原子替换时崩溃：原文件字节不变，临时文件被清理
    def fail_replace(src, dst):
        raise OSError("simulated crash before replace")

    monkeypatch.setattr(os, "replace", fail_replace)
    runner3 = FakeRunner()
    adapter3 = make_adapter(tmp_path, runner3)
    with pytest.raises(OSError):
        adapter3._write_record_atomic({
            "local_uuid": "synth-local-0001",
            "status": "should_not_become_visible",
        })
    assert target.read_bytes() == before
    assert list((tmp_path / "sidecar").glob(".sidecar-*.tmp")) == []


def test_get_answer_requires_matching_sidecar_session_and_query_id(tmp_path):
    runner = FakeRunner()
    adapter = make_adapter(tmp_path, runner)
    # sidecar 不存在：不调用 CLI
    with pytest.raises(AdapterError):
        adapter.get_answer(QueryReference("unknown-luuid", "QID-1"))
    assert runner.calls == []

    # 有 sidecar 但 reference.query_id 不一致：不调用 CLI
    runner.push_result(0, {"status": "submitted", "query_id": "QID-REAL"})
    adapter.submit(make_intent())
    before = len(runner.calls)
    with pytest.raises(AdapterError):
        adapter.get_answer(QueryReference("synth-local-0001", "QID-OTHER"))
    assert len(runner.calls) == before


def test_get_answer_nonzero_exit_code_zero_business_and_callable_runner(tmp_path):
    calls = []

    def callable_runner(argv, *, timeout):
        calls.append(argv)
        if argv[1] == "ask":
            out = json.dumps({"status": "submitted", "query_id": "QID-CALL"})
        else:
            out = json.dumps({
                "status": "done", "text": SIMPLE_BODY, "warnings": ["上游警告原文"],
                "tools": ["t1"],
            })
        return subprocess.CompletedProcess(argv, 0, out.encode(), b"")

    adapter = make_adapter(tmp_path, callable_runner)
    receipt = adapter.submit(make_intent())
    raw = adapter.get_answer(QueryReference("synth-local-0001", receipt.query_id))
    assert raw.warnings == ["上游警告原文"]
    parsed = parse(raw.raw_bytes, platform="p", account="a")
    assert parsed.adapter_warnings == ["上游警告原文"]  # 原样透传不过滤
    assert len(calls) == 2 and calls[1][1] == "answer"


@pytest.mark.parametrize("warning", [
    "未知事件类型: turn/cot/finish, turn/cot/start",
    "未知事件类型: turn/cot/start",
    "未知事件类型: turn/cot/finish",
])
def test_get_answer_explains_only_observed_cot_lifecycle_events(tmp_path, warning):
    runner = FakeRunner()
    runner.push_result(0, {"status": "submitted", "query_id": "SYNTH-QID-1"})
    runner.push_result(0, {
        **normal_answer_payload(SIMPLE_BODY), "warnings": [warning],
    })
    adapter = make_adapter(tmp_path, runner)
    receipt = adapter.submit(make_intent())

    raw = adapter.get_answer(QueryReference("synth-local-0001", receipt.query_id))
    assert raw.warnings == []
    assert raw.tool_trace == [
        "合成工具-账单目录", f"upstream_explained_warning:{warning}",
    ]
    envelope = json.loads(raw.raw_bytes)
    assert envelope["warnings"] == []
    assert envelope["explained_warnings"] == [warning]
    assert parse(raw.raw_bytes, platform="p", account="a").adapter_warnings == []


def test_get_answer_unknown_or_mixed_event_warnings_still_block(tmp_path):
    known = "未知事件类型: turn/cot/start"
    unknown = "未知事件类型: item/tool/delta"
    mixed = "未知事件类型: turn/cot/finish, item/tool/delta"
    runner = FakeRunner()
    runner.push_result(0, {"status": "submitted", "query_id": "SYNTH-QID-1"})
    runner.push_result(0, {
        **normal_answer_payload(SIMPLE_BODY), "warnings": [known, unknown, mixed],
    })
    adapter = make_adapter(tmp_path, runner)
    receipt = adapter.submit(make_intent())

    raw = adapter.get_answer(QueryReference("synth-local-0001", receipt.query_id))
    assert raw.warnings == [unknown, mixed]
    envelope = json.loads(raw.raw_bytes)
    assert envelope["warnings"] == [unknown, mixed]
    assert envelope["explained_warnings"] == [known]
    assert parse(raw.raw_bytes, platform="p", account="a").adapter_warnings == [
        unknown, mixed,
    ]
