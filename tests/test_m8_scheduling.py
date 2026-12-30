"""M8 本地调度、预检、重放、恢复与周期前置测试（全离线合成）。"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from bookkeeper.adapters.base import AdapterError, RawCapture
from bookkeeper.config import Profile
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services.locks import (
    FileLock,
    LockBusy,
    collect_lock_name,
    seal_lock_name,
)
from bookkeeper.services.periods import begin_monthly_close
from bookkeeper.services.rules import load_registry
from bookkeeper.services.source_assembly import build_run_context
from bookkeeper.services.scheduling import (
    TRIGGER_TYPES,
    deterministic_batch_key,
    execute_trigger,
    resolve_trigger_plan,
    run_preflight,
)
from bookkeeper.storage import connect, migrate

R_START = "2027-12-01"
R_END = "2028-01-01"


def _mock_lg_context(tmp_path, registry, *, source_id="mlg", account_id="acc1",
                     coverage_start=R_START, range_pair=(R_START, R_END),
                     records=None, overlap_days=0):
    if records is None:
        records = [{
            "tx_id": "tx-sch-1", "merchant": "超市", "product": "超市采买",
            "paid_at": "2027-12-10T10:00:00+08:00", "paid_amount_minor": 5000,
            "consumption_kind": "ordinary_consumption",
            "merchant_order_no": "mo-sch-1",
        }]
    scenario = {"queries": [{
        "range": list(range_pair),
        "answer": {
            "status": "ok", "declared_count": len(records),
            "source_total_minor": sum(r["paid_amount_minor"] for r in records),
            "records": records,
        },
    }]}
    cfg = {"sources": [{
        "kind": "mock_lingguang", "source_id": source_id,
        "account_id": account_id, "coverage_start": coverage_start,
        "overlap_days": overlap_days, "scenario": scenario,
    }]}
    ctx = build_run_context(registry, cfg, runtime_dir=tmp_path / "rt")
    return ctx, ctx.sources[0].adapter


def test_deterministic_batch_key_and_trigger_set():
    assert TRIGGER_TYPES == frozenset({
        "preflight", "weekly", "monthly_close", "annual_close",
        "manual_replay", "recovery",
    })
    k0 = deterministic_batch_key("weekly", "2028-01-01T09:00:00+08:00",
                                 target_period="2028-01", merge_group="week-month")
    assert k0 == deterministic_batch_key(
        "weekly", "2028-01-01T09:00:00+08:00",
        target_period="2028-01", merge_group="week-month")
    # 同一时刻不同时区写法归一化为同一 Asia/Shanghai iso
    assert k0 == deterministic_batch_key(
        "weekly", "2028-01-01T01:00:00Z",
        target_period="2028-01", merge_group="week-month")
    # 任一要素变化则键变化
    assert k0 != deterministic_batch_key(
        "monthly_close", "2028-01-01T09:00:00+08:00",
        target_period="2028-01", merge_group="week-month")
    assert k0 != deterministic_batch_key(
        "weekly", "2028-01-01T10:00:00+08:00",
        target_period="2028-01", merge_group="week-month")
    assert k0 != deterministic_batch_key(
        "weekly", "2028-01-01T09:00:00+08:00",
        target_period="2027-12", merge_group="week-month")
    assert k0 != deterministic_batch_key(
        "weekly", "2028-01-01T09:00:00+08:00",
        target_period="2028-01", merge_group="")
    with pytest.raises(ValueError):
        deterministic_batch_key("bogus", "2028-01-01T09:00:00+08:00")


def test_default_target_periods_and_resolve_merge_plan():
    p_mc = resolve_trigger_plan("monthly_close", "2028-01-01T08:00:00+08:00")
    assert p_mc["target_period"] == "2027-12"
    p_mc2 = resolve_trigger_plan("monthly_close", "2027-12-01T08:00:00+08:00")
    assert p_mc2["target_period"] == "2027-11"
    p_ac = resolve_trigger_plan("annual_close", "2028-01-01T08:00:00+08:00")
    assert p_ac["target_period"] == "2027"
    p_ac2 = resolve_trigger_plan("annual_close", "2027-06-01T08:00:00+08:00")
    assert p_ac2["target_period"] == "2027"
    p_wk = resolve_trigger_plan("weekly", "2027-12-15T08:00:00+08:00",
                                collect_until="2027-12-14")
    assert p_wk["target_period"] == "2027-12"

    # 2028-01-01 为周六 → 自动识别周月合并
    plan_w = resolve_trigger_plan("weekly", "2028-01-01T09:00:00+08:00",
                                  target_period="2027-12",
                                  collect_until="2028-01-01")
    plan_m = resolve_trigger_plan("monthly_close", "2028-01-01T09:00:00+08:00",
                                  target_period="2027-12",
                                  collect_until="2028-01-01")
    assert plan_w["merge_group"] == "week-month"
    assert plan_m["merge_group"] == "week-month"
    assert plan_w["collect_batch_key"] == plan_m["collect_batch_key"]
    assert plan_w["collect_until"] == plan_m["collect_until"] == "2028-01-01"
    assert plan_w["batch_key"] == plan_m["collect_batch_key"]

    # 非周六 1 日但显式 merge_group 也合并；非合并 weekly 默认 collect_until 为计划日
    plan_mg = resolve_trigger_plan("monthly_close", "2028-02-01T09:00:00+08:00",
                                   merge_group="custom-merge")
    assert plan_mg["merge_group"] == "custom-merge"
    plan_w_alone = resolve_trigger_plan("weekly", "2027-12-15T09:00:00+08:00")
    assert plan_w_alone["merge_group"] in (None, "")
    assert plan_w_alone["collect_until"] == "2027-12-15"


def test_execute_trigger_rejects_invalid_type(conn, course_registry, tmp_path):
    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "not_a_trigger",
                        "2028-01-01T09:00:00+08:00", lock_dir=tmp_path / "lk")


def test_weekly_then_monthly_close_shared_collect_no_duplicate_adapter_calls(
        conn, tmp_path, course_registry):
    ctx, adapter = _mock_lg_context(tmp_path, course_registry)
    reg = course_registry

    w = execute_trigger(conn, reg, "weekly", "2028-01-01T09:00:00+08:00",
                        target_period="2027-12", collect_until=R_END,
                        context=ctx, lock_dir=tmp_path / "locks")
    assert w["trigger_type"] == "weekly"
    assert adapter.ask_count == 1

    m = execute_trigger(conn, reg, "monthly_close", "2028-01-01T09:00:00+08:00",
                        target_period="2027-12", collect_until=R_END,
                        context=ctx, lock_dir=tmp_path / "locks",
                        finalize=False)
    assert m["trigger_type"] == "monthly_close"
    assert m["target_period"] == "2027-12"
    assert m["collect_batch_key"] == w["batch_key"]
    assert m["close"]["status"] == "closing"
    assert adapter.ask_count == 1, "共享采集批次不得重复调用适配器 ask"
    assert conn.execute("SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1

    # 审计只记键与时间
    rows = conn.execute(
        "SELECT result, batch_id, decision FROM audit_record"
        " WHERE action='schedule_trigger'").fetchall()
    assert len(rows) == 2
    assert {r["result"] for r in rows} == {"weekly", "monthly_close"}


def test_annual_close_requires_december_sealed_and_no_partial_year_writes(
        conn, tmp_path, course_registry):
    # 12 月完全未开始 → 拒绝且无 annual batch / period_ledger 年行
    with pytest.raises(ValueError) as ei:
        execute_trigger(conn, course_registry, "annual_close",
                        "2028-01-01T10:00:00+08:00", target_period="2027",
                        lock_dir=tmp_path / "lk")
    msg = str(ei.value)
    assert "12" in msg and ("未封存" in msg or "未启动" in msg)
    assert conn.execute("SELECT COUNT(*) c FROM batch"
                        " WHERE batch_key LIKE 'annual-close:%'").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM period_ledger"
                        " WHERE period='2027'").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM audit_record"
                        " WHERE action='schedule_trigger'").fetchone()["c"] == 0

    # 12 月 closing 但宽限期未过 → finalize 仅预览 → 年结拒绝且无年结残留
    begin_monthly_close(conn, course_registry, period="2027-12",
                        as_of_at="2027-12-20T09:00:00+08:00")
    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "annual_close",
                        "2027-12-25T10:00:00+08:00", target_period="2027",
                        lock_dir=tmp_path / "lk")
    assert conn.execute("SELECT status FROM period_ledger"
                        " WHERE period='2027-12'").fetchone()["status"] == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM period_ledger"
                        " WHERE period='2027'").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM batch"
                        " WHERE batch_key='annual-close:2027'").fetchone()["c"] == 0


def test_annual_close_jan1_finalizes_december_then_begins_year(
        conn, tmp_path, course_registry):
    # 2027-12-01 已 begin 2027-12 月结，deadline 2027-12-08，2028-01-01 已到期
    begin_monthly_close(conn, course_registry, period="2027-12",
                        as_of_at="2027-12-01T09:00:00+08:00")
    # 不传 target_period：annual_close 在 1 月默认目标年为上一年 2027
    res = execute_trigger(conn, course_registry, "annual_close",
                          "2028-01-01T10:00:00+08:00",
                          lock_dir=tmp_path / "lk")
    assert res["trigger_type"] == "annual_close"
    assert res["target_period"] == "2027"
    dec_status = conn.execute(
        "SELECT status FROM period_ledger WHERE period='2027-12'").fetchone()["status"]
    assert dec_status in ("sealed", "sealed_with_exceptions")
    yr_status = conn.execute(
        "SELECT status FROM period_ledger WHERE period='2027'").fetchone()["status"]
    assert yr_status == "closing"
    assert conn.execute("SELECT COUNT(*) c FROM batch"
                        " WHERE batch_key='annual-close:2027'").fetchone()["c"] == 1

    # 已封存年结重放幂等
    again = execute_trigger(conn, course_registry, "annual_close",
                            "2028-01-01T11:00:00+08:00", target_period="2027",
                            lock_dir=tmp_path / "lk")
    assert again["close"]["replayed"] is True


def test_manual_replay_no_adapter_no_new_entries(conn, tmp_path, course_registry):
    ctx, adapter = _mock_lg_context(
        tmp_path, course_registry,
        range_pair=("2026-12-01", "2026-12-15"),
        records=[{"tx_id": "tx-mr-1", "merchant": "超市", "product": "超市采买",
                  "paid_at": "2026-12-06T10:00:00+08:00",
                  "paid_amount_minor": 3000, "consumption_kind": "ordinary_consumption",
                  "merchant_order_no": "mo-mr-1"}])
    ctx.sources[0].coverage_start = "2026-12-01"
    w = execute_trigger(conn, course_registry, "weekly",
                        "2026-12-15T09:00:00+08:00", context=ctx,
                        collect_until="2026-12-15",
                        lock_dir=tmp_path / "lk")
    bkey = w["batch_key"]
    assert adapter.ask_count == 1
    entries_before = conn.execute("SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"]

    mr = execute_trigger(conn, course_registry, "manual_replay",
                         "2026-12-16T09:00:00+08:00", target_batch_key=bkey,
                         lock_dir=tmp_path / "lk")
    assert mr["trigger_type"] == "manual_replay"
    assert mr["target_batch_key"] == bkey
    assert mr["batch"]["replay"] is True
    assert adapter.ask_count == 1  # context=None，不调用适配器
    assert conn.execute("SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == entries_before

    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "manual_replay",
                        "2026-12-16T09:00:00+08:00",
                        lock_dir=tmp_path / "lk")
    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "manual_replay",
                        "2026-12-16T09:00:00+08:00",
                        target_batch_key="missing-batch-abc",
                        lock_dir=tmp_path / "lk")


class _FlakyOrderAdapter:
    """前 fail_times 次 capture 抛可重试 AdapterError，之后返回合法空声明订单。"""

    def __init__(self, fail_times: int):
        self.fail_times = fail_times
        self.calls: list = []

    def capture(self, request):
        self.calls.append(request)
        if len(self.calls) <= self.fail_times:
            raise AdapterError("synthetic transient network failure",
                               retryable=True, failure_scope="source_range")
        raw = json.dumps({
            "range": [request.range_start, request.range_end],
            "declared_count": 0, "empty_declared": True,
            "records": [], "warnings": [],
        }).encode()
        return RawCapture(
            capture_id=request.local_uuid,
            observed_range_start=request.range_start,
            observed_range_end=request.range_end,
            captured_at=iso(now()), raw_bytes=raw,
            source_record_count=0, warnings=[])


def test_recovery_refills_open_gaps_and_recovers_existing_batch(
        conn, tmp_path, course_registry):
    flaky = _FlakyOrderAdapter(fail_times=1)
    cfg = {"sources": [{
        "kind": "mock_taobao", "source_id": "tb-rec", "account_id": "acc-r",
        "coverage_start": "2026-12-01", "overlap_days": 0,
        "scenario": {"orders": []},
    }]}
    ctx = build_run_context(course_registry, cfg, runtime_dir=tmp_path / "rt",
                            adapter_overrides={"tb-rec": flaky})

    # 无 target_batch_key 且无 context → 明确拒绝
    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "recovery",
                        "2026-12-10T09:00:00+08:00", lock_dir=tmp_path / "lk")

    first = execute_trigger(conn, course_registry, "weekly",
                            "2026-12-05T09:00:00+08:00", context=ctx,
                            collect_until="2026-12-05",
                            target_period="2026-12", lock_dir=tmp_path / "lk")
    assert first["batch"]["result"] == "completed_with_open_issues"
    assert conn.execute("SELECT COUNT(*) c FROM coverage_gap WHERE status='open'"
                        ).fetchone()["c"] == 1

    # recovery 不带 target_batch_key：自动优先补开放缺口并追赶游标
    rec = execute_trigger(conn, course_registry, "recovery",
                          "2026-12-06T09:00:00+08:00", context=ctx,
                          collect_until="2026-12-10", target_period="2026-12",
                          lock_dir=tmp_path / "lk")
    assert rec["trigger_type"] == "recovery"
    assert rec["batch"]["result"] == "completed", rec["batch"]
    assert conn.execute("SELECT COUNT(*) c FROM coverage_gap WHERE status='open'"
                        ).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM coverage_gap WHERE status='resolved'"
                        ).fetchone()["c"] >= 1
    cur = conn.execute("SELECT validated_cursor FROM source_cursor"
                       " WHERE source_id='tb-rec'").fetchone()["validated_cursor"]
    assert cur == "2026-12-10"

    # recovery 带 target_batch_key：用持久化 trigger_type 恢复既有批次
    calls_before = len(flaky.calls)
    rec2 = execute_trigger(conn, course_registry, "recovery",
                           "2026-12-11T09:00:00+08:00",
                           target_batch_key=first["batch_key"],
                           lock_dir=tmp_path / "lk")
    assert rec2["batch"]["replay"] is True
    assert len(flaky.calls) == calls_before

    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "recovery",
                        "2026-12-11T09:00:00+08:00",
                        target_batch_key="not-exist-rec",
                        lock_dir=tmp_path / "lk")


def test_lock_contention_period_lock_and_source_lock(
        conn, tmp_path, course_registry):
    lock_dir = tmp_path / "locks"
    # 1) 周期封存锁被占用 → LockBusy 且无 batch/period_ledger 半批写入
    outer = FileLock(lock_dir, seal_lock_name("2027-12"))
    assert outer.acquire()
    try:
        with pytest.raises(LockBusy):
            execute_trigger(conn, course_registry, "monthly_close",
                            "2028-01-01T09:00:00+08:00", target_period="2027-12",
                            lock_dir=lock_dir, lock_timeout=0.15)
        assert conn.execute("SELECT COUNT(*) c FROM batch"
                            " WHERE batch_key LIKE 'monthly-close:%'").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) c FROM period_ledger"
                            " WHERE period='2027-12'").fetchone()["c"] == 0
    finally:
        outer.release()

    # 锁释放后同参数可正常触发（begin 月结成功）
    ok = execute_trigger(conn, course_registry, "monthly_close",
                         "2028-01-01T09:00:00+08:00", target_period="2027-12",
                         lock_dir=lock_dir, lock_timeout=1.0)
    assert ok["close"]["status"] == "closing"

    # 2) 来源采集锁被占用 → weekly 中该来源 locked_out，不生成观察
    ctx, _adapter = _mock_lg_context(tmp_path, course_registry)
    src_lock = FileLock(ctx.lock_dir, collect_lock_name("mlg", "acc1"))
    assert src_lock.acquire()
    try:
        w = execute_trigger(conn, course_registry, "weekly",
                            "2028-01-02T09:00:00+08:00", context=ctx,
                            collect_until="2028-01-02",
                            lock_dir=tmp_path / "trigger_lk")
        assert "mlg" in w["batch"]["collecting"]["locked_out"]
        assert w["batch"]["result"] == "completed_with_open_issues"
        assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0
    finally:
        src_lock.release()


def test_preflight_pure_readonly_and_cli_degraded(
        conn, tmp_path, course_registry):
    rt = tmp_path / "nonexistent_rt_subdir"
    audits_before = conn.execute("SELECT COUNT(*) c FROM audit_record").fetchone()["c"]
    batches_before = conn.execute("SELECT COUNT(*) c FROM batch").fetchone()["c"]

    # 纯 mock 配置 → ok；不创建 runtime_dir，不写审计/批次
    mock_cfg = {"sources": [{
        "kind": "mock_taobao", "source_id": "mt", "account_id": "a",
        "coverage_start": "2026-12-01",
    }]}
    r1 = run_preflight(conn, course_registry, runtime_dir=rt,
                       sources_config=mock_cfg)
    assert r1["status"] == "ok", r1
    assert r1["failed_checks"] == []
    assert not rt.exists(), "run_preflight 不得创建 runtime_dir"
    assert conn.execute("SELECT COUNT(*) c FROM audit_record").fetchone()["c"] == audits_before
    assert conn.execute("SELECT COUNT(*) c FROM batch").fetchone()["c"] == batches_before

    # 不存在的外部 CLI → degraded 而非抛异常，且仍无目录/审计副作用
    lg_cfg = {"sources": [{
        "kind": "lingguang_cli", "account_id": "a", "coverage_start": "2026-12-01",
        "cli_path": str(tmp_path / "absent" / "lingguang-bin"),
    }]}
    r2 = run_preflight(conn, course_registry, runtime_dir=rt,
                       sources_config=lg_cfg)
    assert r2["status"] == "degraded"
    assert any("cli_path" in c for c in r2["failed_checks"])
    assert not rt.exists()
    assert conn.execute("SELECT COUNT(*) c FROM audit_record").fetchone()["c"] == audits_before

    # 非法来源配置（overlap_days != 0 / 秘密字段）→ degraded
    bad_cfg = {"sources": [{
        "kind": "lingguang_cli", "account_id": "a", "coverage_start": "2026-12-01",
        "overlap_days": 2, "token": "TOP-SECRET-DO-NOT-ECHO-123",
    }]}
    r3 = run_preflight(conn, course_registry, sources_config=bad_cfg)
    assert r3["status"] == "degraded"
    assert "TOP-SECRET-DO-NOT-ECHO-123" not in json.dumps(r3, ensure_ascii=False)

    # 只读 SQLite 连接上也可执行（不依赖 fixture 关闭，另开 mode=ro 连接）
    db_file = [r for r in conn.execute("PRAGMA database_list").fetchall()
               if r[1] == "main"][0][2]
    ro_conn = sqlite3.connect(Path(db_file).resolve().as_uri() + "?mode=ro",
                              uri=True)
    try:
        r4 = run_preflight(ro_conn, course_registry, runtime_dir=rt,
                           sources_config=mock_cfg)
        assert r4["status"] == "ok"
    finally:
        ro_conn.close()


def test_double_profile_isolated_dbs_and_category_fallback_not_mixed(
        tmp_path, course_registry, personal_registry):
    assert Profile.COURSE == course_registry.profile
    assert Profile.PERSONAL == personal_registry.profile
    assert course_registry.fallback_targets["classification_fallback"] == "SYS-UNCLASSIFIED-EXPENSE"
    assert personal_registry.fallback_targets["classification_fallback"] == "PE-RESERVE"
    assert "CO-FOOD" not in personal_registry.categories
    assert "PE-FOOD" not in course_registry.categories

    results = {}
    for name, reg in (("course", course_registry), ("personal", personal_registry)):
        cdb = tmp_path / f"{name}.db"
        c = connect(cdb)
        migrate(c)
        ctx, adapter = _mock_lg_context(
            tmp_path / name, reg, source_id=f"{name}_lg",
            range_pair=("2026-12-01", "2026-12-15"),
            records=[{"tx_id": f"tx-{name}-1", "merchant": "沃尔玛",
                      "product": "超市采买", "paid_at": "2026-12-06T10:00:00+08:00",
                      "paid_amount_minor": 4200,
                      "consumption_kind": "ordinary_consumption",
                      "merchant_order_no": f"mo-{name}-1"}])
        ctx.sources[0].coverage_start = "2026-12-01"
        out = execute_trigger(c, reg, "weekly", "2026-12-15T09:00:00+08:00",
                              context=ctx, collect_until="2026-12-15",
                              lock_dir=tmp_path / name / "locks")
        assert out["batch"]["result"] == "completed"
        cats = [r["category_id"] for r in c.execute(
            "SELECT DISTINCT category_id FROM ledger_entry").fetchall()]
        assert cats == ["CO-FOOD"] if name == "course" else cats == ["PE-FOOD"]
        results[name] = (cdb, cats, c.execute(
            "SELECT COUNT(*) FROM economic_event").fetchone()[0])
        c.close()

    # 两库完全独立，互不影响对方批次与分录
    c_other = sqlite3.connect(results["personal"][0])
    assert c_other.execute("SELECT COUNT(*) FROM ledger_entry"
                           " WHERE category_id='CO-FOOD'").fetchone()[0] == 0
    c_other.close()


# ---------------- PLAN_APPROVED v1.2 审查整改回归（M-01 / M-02 / M-03 / M-07 / M-08） ----------------

def test_m01_non_terminal_collecting_replay_recovery_guarded(
        conn, tmp_path, course_registry):
    from bookkeeper.services.batch import get_or_create_batch
    from bookkeeper.services.context import RunContext

    ctx, _adapter = _mock_lg_context(
        tmp_path, course_registry, range_pair=("2027-12-01", "2027-12-20"),
        coverage_start="2027-12-01")

    # 1) 崩溃在 collecting 的批次（0 缺口），无 context 的 manual_replay/recovery 拒绝且不改变状态
    get_or_create_batch(conn, "b-crash-col", "weekly", "2027-12")
    conn.execute("UPDATE batch SET current_stage='collecting', result=NULL,"
                 " finished_at=NULL WHERE batch_key='b-crash-col'")

    def snap(bk="b-crash-col"):
        r = conn.execute("SELECT current_stage, result, finished_at FROM batch"
                         " WHERE batch_key=?", (bk,)).fetchone()
        return (r["current_stage"], r["result"], r["finished_at"])

    before = snap()
    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "manual_replay",
                        "2027-12-20T09:00:00+08:00", target_batch_key="b-crash-col",
                        lock_dir=tmp_path / "lk")
    assert snap() == before

    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "recovery",
                        "2027-12-20T09:00:00+08:00", target_batch_key="b-crash-col",
                        context=None, lock_dir=tmp_path / "lk")
    assert snap() == before

    empty_ctx = RunContext(registry=course_registry,
                           evidence_store=ctx.evidence_store,
                           lock_dir=ctx.lock_dir, sources=[])
    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "recovery",
                        "2027-12-20T09:00:00+08:00", target_batch_key="b-crash-col",
                        context=empty_ctx, lock_dir=tmp_path / "lk")
    assert snap() == before
    assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM audit_record"
                        " WHERE action='schedule_trigger'").fetchone()["c"] == 0

    # 2) manual_replay 拒绝其他非允许阶段
    for st in ("created", "processing", "failed", "ready_to_post"):
        bk = f"b-stage-{st}"
        get_or_create_batch(conn, bk, "weekly", "2027-12")
        conn.execute("UPDATE batch SET current_stage=?, result=NULL WHERE batch_key=?",
                     (st, bk))
        with pytest.raises(ValueError):
            execute_trigger(conn, course_registry, "manual_replay",
                            "2027-12-20T09:00:00+08:00", target_batch_key=bk,
                            lock_dir=tmp_path / "lk")
        assert snap(bk)[0] == st

    # 3) 带非空 context 的 recovery 能正常从 collecting 补采恢复
    rec = execute_trigger(conn, course_registry, "recovery",
                          "2027-12-20T10:00:00+08:00", target_batch_key="b-crash-col",
                          context=ctx, collect_until="2027-12-20",
                          lock_dir=tmp_path / "lk")
    assert rec["batch"]["result"] in ("completed", "completed_with_open_issues")
    assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


def test_m02_merged_monthly_close_context_and_source_lock_gap(
        conn, tmp_path, course_registry):
    # 1) 显式 merge_group 且无 context/sources → ValueError，不建伪 weekly 或月结批次
    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "monthly_close",
                        "2028-01-01T09:00:00+08:00", target_period="2027-12",
                        merge_group="week-month", collect_until=R_END,
                        context=None, lock_dir=tmp_path / "lk")
    assert conn.execute("SELECT COUNT(*) c FROM batch").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM period_ledger").fetchone()["c"] == 0

    ctx, adapter = _mock_lg_context(tmp_path, course_registry, overlap_days=0)
    from bookkeeper.services.context import RunContext
    empty_ctx = RunContext(registry=course_registry,
                           evidence_store=ctx.evidence_store,
                           lock_dir=ctx.lock_dir, sources=[])
    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "monthly_close",
                        "2028-01-01T09:00:00+08:00", target_period="2027-12",
                        merge_group="week-month", collect_until=R_END,
                        context=empty_ctx, lock_dir=tmp_path / "lk")
    assert conn.execute("SELECT COUNT(*) c FROM batch").fetchone()["c"] == 0

    # 2) 仅自动周六 1 日且无 context.sources → 退化为非合并月结（无伪采集批次）
    auto = execute_trigger(conn, course_registry, "monthly_close",
                           "2028-01-01T09:00:00+08:00", target_period="2027-12",
                           collect_until=R_END, context=None,
                           lock_dir=tmp_path / "lk", finalize=False)
    assert auto["collect_batch_key"] is None
    assert auto["merge_group"] in (None, "")
    assert auto["close"]["status"] == "closing"
    trig_types = [r["trigger_type"] for r in conn.execute(
        "SELECT trigger_type FROM batch").fetchall()]
    assert trig_types == ["monthly_close"], trig_types
    assert conn.execute("SELECT status FROM period_ledger WHERE period='2027-12'"
                        ).fetchone()["status"] == "closing"

    # 3) reviewer 精确复现：显式 merge_group='week-month'，持来源锁 → 先登记 gap 再 LockBusy
    conn2 = connect(tmp_path / "m02.db")
    migrate(conn2)
    try:
        ctx2, adapter2 = _mock_lg_context(tmp_path / "case3", course_registry, overlap_days=0)
        src = ctx2.sources[0]
        held = FileLock(ctx2.lock_dir, collect_lock_name(src.source_id, src.account_id))
        assert held.acquire()
        try:
            with pytest.raises(LockBusy):
                execute_trigger(conn2, course_registry, "monthly_close",
                                "2028-01-01T09:00:00+08:00",
                                target_period="2027-12",
                                merge_group="week-month", collect_until="2028-01-01",
                                context=ctx2, lock_dir=tmp_path / "m02_lk",
                                lock_timeout=1.0)
        finally:
            held.release()

        assert adapter2.ask_count == 0
        gaps = conn2.execute("SELECT status, reason FROM coverage_gap").fetchall()
        assert len(gaps) == 1
        assert gaps[0]["status"] == "open"
        assert gaps[0]["reason"] == "source_lock_busy"
        assert conn2.execute("SELECT COUNT(*) c FROM batch"
                             " WHERE batch_key='monthly-close:2027-12'").fetchone()["c"] == 0
        assert conn2.execute("SELECT COUNT(*) c FROM period_ledger"
                             " WHERE period='2027-12'").fetchone()["c"] == 0

        # 释放锁后再跑月结：补采缺口 resolved，正常进入 closing，观察非 0
        m2 = execute_trigger(conn2, course_registry, "monthly_close",
                             "2028-01-01T10:00:00+08:00", target_period="2027-12",
                             merge_group="week-month", collect_until="2028-01-01",
                             context=ctx2, lock_dir=tmp_path / "m02_lk",
                             finalize=False)
        assert m2["close"]["status"] == "closing"
        assert conn2.execute("SELECT COUNT(*) c FROM coverage_gap"
                             " WHERE status='resolved'").fetchone()["c"] == 1
        assert conn2.execute("SELECT COUNT(*) c FROM coverage_gap"
                             " WHERE status IN ('open','refilling')").fetchone()["c"] == 0
        assert adapter2.ask_count == 1
        assert conn2.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1

        # 宽限期后 finalize 可正常封存（非 0 观察、缺口已解决）
        fin = execute_trigger(conn2, course_registry, "monthly_close",
                              "2028-01-09T10:00:00+08:00", target_period="2027-12",
                              context=ctx2, lock_dir=tmp_path / "m02_lk",
                              finalize=True)
        assert fin["close"]["status"] in ("sealed", "sealed_with_exceptions")
        assert conn2.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1
    finally:
        conn2.close()


def test_m03_batch_lock_unified_concurrent_replay_lock_busy(
        tmp_path, course_registry):
    import threading
    from bookkeeper.services.scheduling import (
        batch_lock_name,
        lock_name_for_trigger,
        resolve_trigger_plan,
    )
    from bookkeeper.services.batch import get_or_create_batch

    assert callable(batch_lock_name)
    sched = "2026-12-15T09:00:00+08:00"
    plan = resolve_trigger_plan("weekly", sched, target_period="2026-12")
    bk = plan["batch_key"]
    assert lock_name_for_trigger("weekly", sched, target_period="2026-12") == batch_lock_name(bk)
    assert lock_name_for_trigger("manual_replay", sched, target_batch_key=bk) == batch_lock_name(bk)
    assert lock_name_for_trigger("recovery", sched, target_batch_key=bk) == batch_lock_name(bk)
    r_plan = resolve_trigger_plan("recovery", sched, target_period="2026-12")
    assert lock_name_for_trigger("recovery", sched, target_period="2026-12") == batch_lock_name(r_plan["batch_key"])

    db_path = tmp_path / "conc.db"
    init_conn = connect(db_path)
    migrate(init_conn)
    init_conn.close()

    started = threading.Event()
    go = threading.Event()

    class _BlockingOrderAdapter:
        def capture(self, request):
            started.set()
            go.wait(timeout=5)
            raw = json.dumps({
                "range": [request.range_start, request.range_end],
                "declared_count": 0, "empty_declared": True,
                "records": [], "warnings": [],
            }).encode()
            return RawCapture(
                capture_id=request.local_uuid,
                observed_range_start=request.range_start,
                observed_range_end=request.range_end,
                captured_at=iso(now()), raw_bytes=raw, warnings=[])

    cfg = {"sources": [{
        "kind": "mock_taobao", "source_id": "tb-conc", "account_id": "acc-conc",
        "coverage_start": "2026-12-01", "overlap_days": 0, "scenario": {"orders": []},
    }]}
    ctx = build_run_context(course_registry, cfg, runtime_dir=tmp_path / "rt",
                            adapter_overrides={"tb-conc": _BlockingOrderAdapter()})

    w_plan = resolve_trigger_plan("weekly", sched, target_period="2026-12",
                                  collect_until="2026-12-15")
    target_bk = w_plan["batch_key"]
    # 预创建与 execute_trigger 内层完全一致的批次键
    # （非合并 weekly 的 batch_key 由 target_period/merge_group 确定）
    errors: list = []
    done_summaries: list = []

    def run_weekly():
        c = connect(db_path)
        try:
            s = execute_trigger(c, course_registry, "weekly", sched,
                                target_period="2026-12", context=ctx,
                                collect_until="2026-12-15",
                                lock_dir=tmp_path / "locks", lock_timeout=2.0)
            done_summaries.append(s)
        except Exception as exc:
            errors.append(exc)
        finally:
            c.close()

    t = threading.Thread(target=run_weekly)
    t.start()
    assert started.wait(timeout=5), "weekly 适配器未按时进入阻塞"

    c2 = connect(db_path)
    try:
        # 同 batch_key 的 manual_replay：因同批次锁冲突抛 LockBusy，不得进入 collecting 状态竞争
        with pytest.raises(LockBusy):
            execute_trigger(c2, course_registry, "manual_replay",
                            "2026-12-15T09:05:00+08:00", target_batch_key=target_bk,
                            lock_dir=tmp_path / "locks", lock_timeout=0.2)
    finally:
        c2.close()
    go.set()
    t.join(timeout=10)
    assert errors == [], errors
    assert done_summaries and done_summaries[0]["batch"]["result"] in (
        "completed", "completed_with_open_issues")

    # 直接预持 batch_lock_name 时 weekly 也抛 LockBusy
    held = FileLock(tmp_path / "locks", batch_lock_name(target_bk))
    assert held.acquire()
    c3 = connect(db_path)
    try:
        with pytest.raises(LockBusy):
            execute_trigger(c3, course_registry,
                            "weekly", sched, target_period="2026-12",
                            context=ctx, collect_until="2026-12-15",
                            lock_dir=tmp_path / "locks", lock_timeout=0.2)
    finally:
        held.release()
        c3.close()


def test_m07_internal_close_batches_rejected_and_unchanged(
        conn, course_registry, tmp_path):
    begin_monthly_close(conn, course_registry, period="2026-11",
                        as_of_at="2026-12-15T09:00:00+08:00")
    internal_bks = ["monthly-close:2026-11"]
    # 额外覆盖 annual-close 前缀与 checkpoint 标志分支
    conn.execute(
        "INSERT INTO batch (batch_key, trigger_type, current_stage, checkpoint,"
        " platform_status, result, finished_at) VALUES"
        " ('annual-close:2026', 'annual_close', 'completed', '{}', NULL,"
        " 'final_pack_generated', 't'),"
        " ('synthetic-flag-b', 'weekly', 'completed', '{\"monthly_close\": true}', NULL,"
        " 'final_pack_generated', 't'),"
        " ('monthly-close:prefix-only', 'weekly', 'completed', '{}', NULL,"
        " 'completed', 't')")
    internal_bks += ["annual-close:2026", "synthetic-flag-b", "monthly-close:prefix-only"]

    for bk in internal_bks:
        before = conn.execute("SELECT current_stage, result FROM batch WHERE batch_key=?",
                              (bk,)).fetchone()
        for trig in ("manual_replay", "recovery"):
            with pytest.raises(ValueError):
                execute_trigger(conn, course_registry, trig,
                                "2026-12-20T09:00:00+08:00", target_batch_key=bk,
                                lock_dir=tmp_path / "lk")
            after = conn.execute("SELECT current_stage, result FROM batch WHERE batch_key=?",
                                 (bk,)).fetchone()
            assert after["result"] == before["result"]
            assert after["current_stage"] == before["current_stage"]


def test_m08_annual_close_december_then_year_lock_order(
        conn, tmp_path, course_registry):
    lock_dir = tmp_path / "locks"
    # 1) 外部预持 seal-2027-12 → annual_close LockBusy 不绕过
    held_dec = FileLock(lock_dir, seal_lock_name("2027-12"))
    assert held_dec.acquire()
    try:
        with pytest.raises(LockBusy):
            execute_trigger(conn, course_registry, "annual_close",
                            "2028-01-01T10:00:00+08:00", target_period="2027",
                            lock_dir=lock_dir, lock_timeout=0.2)
        assert conn.execute("SELECT COUNT(*) c FROM period_ledger").fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) c FROM batch").fetchone()["c"] == 0
    finally:
        held_dec.release()

    # 2) 外部预持 seal-2027（年锁）→ annual_close LockBusy，且先前获取的 Dec 锁被释放
    held_yr = FileLock(lock_dir, seal_lock_name("2027"))
    assert held_yr.acquire()
    try:
        with pytest.raises(LockBusy):
            execute_trigger(conn, course_registry, "annual_close",
                            "2028-01-01T10:00:00+08:00", target_period="2027",
                            lock_dir=lock_dir, lock_timeout=0.2)
    finally:
        held_yr.release()

    probe = FileLock(lock_dir, seal_lock_name("2027-12"))
    assert probe.acquire(), "annual_close 抛 LockBusy 后不得残留持有 12 月锁"
    probe.release()

    # 3) 正常进入后因 12 月未封存抛 ValueError 时，两把锁也必须释放
    with pytest.raises(ValueError):
        execute_trigger(conn, course_registry, "annual_close",
                        "2028-01-01T10:00:00+08:00", target_period="2027",
                        lock_dir=lock_dir, lock_timeout=1.0)
    for lp in ("2027-12", "2027"):
        p2 = FileLock(lock_dir, seal_lock_name(lp))
        assert p2.acquire()
        p2.release()


# ---------------- PLAN_APPROVED v1.3（M-12 R8-01 / M-13 R8-02） ----------------

def test_m12_r8_01_merged_monthly_close_batch_lock_event_interleave(
        tmp_path, course_registry, monkeypatch):
    import threading
    import bookkeeper.services.scheduling as sch

    sched = "2028-01-01T09:00:00+08:00"  # 周六 1 日
    cbk = sch.deterministic_batch_key("weekly", sch._norm_iso(sched),
                                      target_period="2028-01",
                                      merge_group="week-month")
    plan_w = sch.resolve_trigger_plan("weekly", sched, target_period="2027-12",
                                      merge_group="week-month", collect_until=R_END)
    plan_m = sch.resolve_trigger_plan("monthly_close", sched, target_period="2027-12",
                                      merge_group="week-month", collect_until=R_END)
    assert plan_w["batch_key"] == cbk and plan_m["collect_batch_key"] == cbk

    db_path = tmp_path / "r8_01.db"
    init_c = connect(db_path)
    migrate(init_c)
    init_c.close()

    started = threading.Event()
    go = threading.Event()

    class _BlockingOrderAdapter:
        def capture(self, request):
            started.set()
            go.wait(timeout=5)
            raw = json.dumps({
                "range": [request.range_start, request.range_end],
                "declared_count": 0, "empty_declared": True,
                "records": [], "warnings": [],
            }).encode()
            return RawCapture(
                capture_id=request.local_uuid,
                observed_range_start=request.range_start,
                observed_range_end=request.range_end,
                captured_at=iso(now()), raw_bytes=raw, warnings=[])

    cfg = {"sources": [{
        "kind": "mock_taobao", "source_id": "tb-r8", "account_id": "acc-r8",
        "coverage_start": "2027-12-01", "overlap_days": 0, "scenario": {"orders": []},
    }]}
    # 两个 context 故意携带不同的 context.lock_dir：M-13 下不传显式 lock_dir 也应锚定同一 DB locks 目录
    ctx_a = build_run_context(course_registry, cfg, runtime_dir=tmp_path / "rt_a",
                              adapter_overrides={"tb-r8": _BlockingOrderAdapter()})
    ctx_a.lock_dir = tmp_path / "ctx_a_locks"
    ctx_b = build_run_context(course_registry, cfg, runtime_dir=tmp_path / "rt_b")
    ctx_b.lock_dir = tmp_path / "ctx_b_locks"

    calls = []
    orig_run_batch = sch.run_batch

    def spy_run_batch(conn, batch_key, registry, *args, **kwargs):
        calls.append((threading.get_ident(), batch_key, kwargs.get("trigger_type")))
        return orig_run_batch(conn, batch_key, registry, *args, **kwargs)
    monkeypatch.setattr(sch, "run_batch", spy_run_batch)

    errors: list = []
    summaries: list = []
    lock_dir_default = db_path.parent / "locks"
    expected_batch_lock_file = lock_dir_default / f"{sch.batch_lock_name(cbk)}.lock"

    def run_weekly():
        c = connect(db_path)
        try:
            s = execute_trigger(c, course_registry, "weekly", sched,
                                target_period="2027-12", merge_group="week-month",
                                context=ctx_a, collect_until=R_END,
                                lock_timeout=2.0)  # 不传显式 lock_dir
            summaries.append(s)
        except Exception as exc:
            errors.append(exc)
        finally:
            c.close()

    t = threading.Thread(target=run_weekly)
    t.start()
    try:
        assert started.wait(timeout=5), "weekly 未进入适配器阻塞点"
        assert expected_batch_lock_file.exists(), "weekly 批次锁应位于 <db目录>/locks 下"

        main_tid = threading.get_ident()
        c2 = connect(db_path)
        try:
            with pytest.raises(LockBusy):
                execute_trigger(c2, course_registry, "monthly_close", sched,
                                target_period="2027-12", merge_group="week-month",
                                context=ctx_b, collect_until=R_END,
                                lock_timeout=0.2)  # 不传显式 lock_dir
            # 绝不进入内层 run_batch（主线程 0 次 run_batch 调用）
            assert [x for x in calls if x[0] == main_tid] == []
            # 未留下月结批次或 closing 行、无 schedule_trigger 审计
            assert c2.execute("SELECT COUNT(*) c FROM batch"
                              " WHERE batch_key='monthly-close:2027-12'").fetchone()["c"] == 0
            assert c2.execute("SELECT COUNT(*) c FROM period_ledger"
                              " WHERE period='2027-12'").fetchone()["c"] == 0
            assert c2.execute("SELECT COUNT(*) c FROM audit_record"
                              " WHERE action='schedule_trigger'"
                              " AND result='monthly_close'").fetchone()["c"] == 0
        finally:
            c2.close()

        # 部分获取的 seal-2027-12 锁也已被 ExitStack 逆序释放
        probe_seal = FileLock(lock_dir_default, seal_lock_name("2027-12"))
        assert probe_seal.acquire(blocking=True, timeout=0.5)
        probe_seal.release()
    finally:
        go.set()
        t.join(timeout=10)
    assert not t.is_alive(), "weekly 线程未正常结束"
    assert errors == [], errors
    assert len(summaries) == 1
    assert summaries[0]["batch"]["result"] in ("completed", "completed_with_open_issues")
    assert summaries[0]["batch_key"] == cbk

    # weekly 完成后串行补跑合并月结：可正常进入 closing
    c3 = connect(db_path)
    try:
        m = execute_trigger(c3, course_registry, "monthly_close", sched,
                            target_period="2027-12", merge_group="week-month",
                            context=ctx_b, collect_until=R_END,
                            lock_timeout=2.0, finalize=False)
        assert m["collect_batch_key"] == cbk
        assert m["close"]["status"] == "closing"
        assert c3.execute("SELECT status FROM period_ledger WHERE period='2027-12'"
                          ).fetchone()["status"] == "closing"
    finally:
        c3.close()


def test_m13_r8_02_lock_path_consistency_across_entry_points(
        tmp_path, course_registry):
    from bookkeeper.services.scheduling import batch_lock_name, default_lock_dir

    sched = "2026-12-15T09:00:00+08:00"
    cu = "2026-12-15"
    plan_w = resolve_trigger_plan("weekly", sched, target_period="2026-12",
                                  collect_until=cu)
    bkey = plan_w["batch_key"]

    db_path = tmp_path / "r8_02.db"
    c = connect(db_path)
    migrate(c)
    expected_dir = (db_path.parent / "locks").resolve()
    expected_file = (expected_dir / f"{batch_lock_name(bkey)}.lock").resolve()
    assert Path(default_lock_dir(c)).resolve() == expected_dir

    # 先正常跑一次 weekly 使 bkey 批次存在且终态，便于 manual_replay 测试锁冲突而非参数错误
    ctx_cfg = {"sources": [{
        "kind": "mock_lingguang", "source_id": "ml-r8", "account_id": "a-r8",
        "coverage_start": "2026-12-01", "overlap_days": 0,
        "scenario": {"queries": [{
            "range": ["2026-12-01", cu],
            "answer": {"status": "ok", "declared_count": 0, "source_total_minor": 0,
                       "empty_declared": True, "records": []},
        }]},
    }]}
    ctx = build_run_context(course_registry, ctx_cfg, runtime_dir=tmp_path / "rt_r8")
    # 故意把 context.lock_dir 指到另一个目录：不传显式 lock_dir 时触发锁不得漂移到这里
    ctx.lock_dir = tmp_path / "ctx_different_locks"
    w0 = execute_trigger(c, course_registry, "weekly", sched,
                         target_period="2026-12", collect_until=cu,
                         context=ctx, lock_timeout=2.0)
    assert w0["batch_key"] == bkey
    assert expected_file.exists(), "weekly 触发锁文件必须在 <db目录>/locks 下"
    assert not (ctx.lock_dir / f"{batch_lock_name(bkey)}.lock").exists(), \
        "触发锁不得写入 context.lock_dir"
    assert Path(default_lock_dir(c)).resolve() == expected_dir

    # 外部预持唯一锁文件 <db目录>/locks/<batch_lock_name>.lock
    held = FileLock(expected_dir, batch_lock_name(bkey))
    assert held.acquire()
    try:
        # 1) 带 context 的 weekly：同一锁文件互斥
        with pytest.raises(LockBusy):
            execute_trigger(c, course_registry, "weekly", sched,
                            target_period="2026-12", collect_until=cu,
                            context=ctx, lock_timeout=0.2)
        assert not (ctx.lock_dir / f"{batch_lock_name(bkey)}.lock").exists()

        # 2) 无 context 的 manual_replay（以及带 context 时）：同一锁文件互斥
        with pytest.raises(LockBusy):
            execute_trigger(c, course_registry, "manual_replay", sched,
                            target_batch_key=bkey, context=None,
                            lock_timeout=0.2)
        with pytest.raises(LockBusy):
            execute_trigger(c, course_registry, "manual_replay", sched,
                            target_batch_key=bkey, context=ctx,
                            lock_timeout=0.2)

        # 3) CLI run-batch --sources-config 同一 batch_key 在同一 DB：同一锁文件互斥
        import subprocess as sp
        import sys as _sys
        from bookkeeper.config import PROJECT_ROOT as PR
        cfg_path = tmp_path / "cli_sources_r8.json"
        cfg_path.write_text(json.dumps(ctx_cfg), encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(PR) / "src")
        proc = sp.run(
            [_sys.executable, "-m", "bookkeeper.cli.main", "run-batch", bkey,
             "--sources-config", str(cfg_path), "--db", str(db_path),
             "--runtime-dir", str(tmp_path / "rt_cli_r8"), "--collect-until", cu],
            env=env, cwd=PR, text=True, capture_output=True, timeout=30)
        assert proc.returncode == 2, (proc.returncode, proc.stdout, proc.stderr)
        assert json.loads(proc.stdout.strip())["status"] == "error"

        # 显式传 lock_dir 参数时仍尊重显式参数（不受默认锁冲突影响，不报错 LockBusy）
        explicit_lk = tmp_path / "explicit_override_locks"
        mr_explicit = execute_trigger(c, course_registry, "manual_replay", sched,
                                      target_batch_key=bkey, context=None,
                                      lock_dir=explicit_lk, lock_timeout=1.0)
        assert mr_explicit["batch"]["replay"] is True
    finally:
        held.release()

    # 释放后无显式 lock_dir 的 manual_replay 与 CLI 均可正常执行
    mr_ok = execute_trigger(c, course_registry, "manual_replay", sched,
                            target_batch_key=bkey, lock_timeout=1.0)
    assert mr_ok["batch"]["replay"] is True
    c.close()
