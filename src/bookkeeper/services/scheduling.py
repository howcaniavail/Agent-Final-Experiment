"""本地调度（M8 非 OpenClaw 部分）：触发计划、互斥锁、预检、重放与恢复。

边界：
- 不注册 Cron、不访问 OpenClaw、不执行外部进程或 HTTP（preflight 仅做
  本地只读检查：SELECT、规则数、父目录可写性、非变异 parser 可用性判断、
  CLI 文件存在性、回环 base_url）；
- 所有周期/年结前置条件复用 periods.py / annual.py 既有状态机，不绕过
  `_december_prerequisite`；
- 互斥锁 FileLock 在 SQLite 事务之外获取/释放；批次级触发统一使用
  `batch_lock_name(batch_key)`；annual_close 固定先 `seal-<year>-12` 后 `seal-<year>` 嵌套加锁。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from bookkeeper.domain.timeutil import iso, parse
from bookkeeper.services.annual import (
    begin_annual_close,
    finalize_annual_close,
)
from bookkeeper.services.batch import run_batch
from bookkeeper.services.capture import register_gap
from bookkeeper.services.locks import FileLock, LockBusy, seal_lock_name
from bookkeeper.services.periods import (
    begin_monthly_close,
    finalize_monthly_close,
)
from bookkeeper.services.source_assembly import (
    _is_loopback_url,
    check_cli_path_available,
    is_parser_available,
    normalize_sources_pure,
)
from bookkeeper.services.helpers import audit

TRIGGER_TYPES = frozenset({
    "preflight", "weekly", "monthly_close", "annual_close",
    "manual_replay", "recovery",
})

_SEALED_STATUSES = frozenset({"sealed", "sealed_with_exceptions"})
_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_YEAR_RE = re.compile(r"^\d{4}$")
_REPLAYABLE_STAGES = frozenset({
    "completed", "completed_with_open_issues", "awaiting_feedback",
})
_PIPELINE_TRIGGER_TYPES = frozenset({"weekly", "recovery", "manual_replay"})


def _norm_iso(value: str | datetime) -> str:
    if isinstance(value, datetime):
        return iso(value)
    return iso(parse(str(value)))


def _prev_month(year: int, month: int) -> str:
    if month == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{month - 1:02d}"


def _next_month_first(period: str) -> str:
    y, m = int(period[:4]), int(period[5:7])
    if m == 12:
        return f"{y + 1:04d}-01-01"
    return f"{y:04d}-{m + 1:02d}-01"


def _validate_period_str(period: str, kind: str) -> None:
    if kind == "month" and (not isinstance(period, str) or not _MONTH_RE.match(period)):
        raise ValueError(f"target_period 月度周期非法（须 YYYY-MM）: {period!r}")
    if kind == "year" and (not isinstance(period, str) or not _YEAR_RE.match(period)):
        raise ValueError(f"target_period 年度非法（须 YYYY）: {period!r}")


def deterministic_batch_key(trigger_type: str, scheduled_at: str | datetime,
                            target_period: str | None = None,
                            merge_group: str = "") -> str:
    """由触发类型、归一化计划时刻、目标周期与合并组确定批次键（同参恒定）。"""
    if trigger_type not in TRIGGER_TYPES:
        raise ValueError(f"非法 trigger_type: {trigger_type}")
    norm = _norm_iso(scheduled_at)
    basis = json.dumps(
        [trigger_type, norm, target_period or "", merge_group or ""],
        ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]
    return f"{trigger_type}-{digest}"


def batch_lock_name(batch_key: str) -> str:
    """批次级互斥锁名：同一实际 batch_key 的所有触发/CLI 入口锁名完全相等。"""
    return f"trigger-{hashlib.sha256(f'batch:{batch_key}'.encode('utf-8')).hexdigest()[:32]}"


def resolve_trigger_plan(trigger_type: str, scheduled_at: str | datetime, *,
                         target_period: str | None = None,
                         merge_group: str | None = None,
                         collect_until: str | None = None) -> dict:
    """解析触发计划：默认目标周期、周月同日合并组与共享采集批次键。

    日期区间一律 [start, end)；返回 `scheduled_at` 为 Asia/Shanghai ISO 字符串。
    """
    if trigger_type not in TRIGGER_TYPES:
        raise ValueError(f"非法 trigger_type: {trigger_type}")
    if merge_group is not None and not isinstance(merge_group, str):
        raise ValueError("merge_group 必须为非空字符串或 None")

    sched_iso = _norm_iso(scheduled_at)
    sched_dt = parse(sched_iso)
    local_day = sched_dt.date()
    month_str = local_day.strftime("%Y-%m")
    explicit_mg = merge_group if (isinstance(merge_group, str) and merge_group) else None

    if trigger_type == "monthly_close":
        period = target_period or _prev_month(local_day.year, local_day.month)
        _validate_period_str(period, "month")
        auto = local_day.day == 1 and local_day.weekday() == 5
        mg = explicit_mg or ("week-month" if auto else None)
        if mg:
            cu = collect_until or _next_month_first(period)
            collect_tp = month_str
            cbk = deterministic_batch_key(
                "weekly", sched_iso, target_period=collect_tp, merge_group=mg)
        else:
            cu = collect_until
            collect_tp = None
            cbk = None
        return {
            "trigger_type": trigger_type, "scheduled_at": sched_iso,
            "target_period": period, "merge_group": mg,
            "collect_until": cu, "collect_target_period": collect_tp,
            "collect_batch_key": cbk, "batch_key": cbk,
            "batch_target_period": collect_tp,
        }

    if trigger_type == "weekly":
        auto = local_day.day == 1 and local_day.weekday() == 5
        mg = explicit_mg or ("week-month" if auto else None)
        if mg:
            closed_period = (target_period if (target_period and len(target_period) == 7)
                             else _prev_month(local_day.year, local_day.month))
            _validate_period_str(closed_period, "month")
            cu = collect_until or _next_month_first(closed_period)
            collect_tp = month_str
            cbk = deterministic_batch_key(
                "weekly", sched_iso, target_period=collect_tp, merge_group=mg)
            return {
                "trigger_type": trigger_type, "scheduled_at": sched_iso,
                "target_period": target_period or cu[:7],
                "batch_target_period": collect_tp,
                "merge_group": mg, "collect_until": cu,
                "collect_target_period": collect_tp,
                "collect_batch_key": cbk, "batch_key": cbk,
            }
        tp = target_period or (collect_until[:7] if collect_until else month_str)
        cu = collect_until or local_day.isoformat()
        bk = deterministic_batch_key("weekly", sched_iso, target_period=tp,
                                     merge_group="")
        return {
            "trigger_type": trigger_type, "scheduled_at": sched_iso,
            "target_period": tp, "batch_target_period": tp,
            "merge_group": None, "collect_until": cu,
            "collect_target_period": tp, "collect_batch_key": bk,
            "batch_key": bk,
        }

    if trigger_type == "annual_close":
        year = target_period or (str(local_day.year - 1) if local_day.month == 1
                                 else str(local_day.year))
        _validate_period_str(year, "year")
        return {
            "trigger_type": trigger_type, "scheduled_at": sched_iso,
            "target_period": year, "merge_group": explicit_mg,
            "collect_until": collect_until, "collect_target_period": None,
            "collect_batch_key": None, "batch_key": None,
            "batch_target_period": year,
        }

    # preflight / manual_replay / recovery
    return {
        "trigger_type": trigger_type, "scheduled_at": sched_iso,
        "target_period": target_period or (month_str if trigger_type == "recovery" else None),
        "merge_group": explicit_mg, "collect_until": collect_until,
        "collect_target_period": None, "collect_batch_key": None,
        "batch_key": (deterministic_batch_key(trigger_type, sched_iso,
                                              target_period=target_period,
                                              merge_group=merge_group or "")
                      if trigger_type == "recovery" else None),
        "batch_target_period": target_period,
    }


def lock_name_for_trigger(trigger_type: str, scheduled_at: str | datetime, *,
                          target_period: str | None = None,
                          merge_group: str | None = None,
                          target_batch_key: str | None = None,
                          collect_until: str | None = None) -> str:
    """互斥锁文件名：月/年结用 seal_lock_name；批次类统一 batch_lock_name(实际批次键)。"""
    plan = resolve_trigger_plan(trigger_type, scheduled_at,
                                target_period=target_period,
                                merge_group=merge_group,
                                collect_until=collect_until)
    if trigger_type in ("monthly_close", "annual_close"):
        return seal_lock_name(plan["target_period"])
    if trigger_type in ("manual_replay", "recovery") and target_batch_key:
        return batch_lock_name(target_batch_key)
    bk = plan.get("batch_key") or plan["scheduled_at"]
    return batch_lock_name(bk)


def default_lock_dir(conn: sqlite3.Connection) -> Path:
    """默认调度/批次锁目录：<数据库文件所在目录>/locks（内存库用进程临时目录）。"""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        for r in rows:
            if r[1] == "main" and r[2]:
                return Path(r[2]).resolve().parent / "locks"
    except sqlite3.Error:
        pass
    return Path(tempfile.gettempdir()) / f"bookkeeper-locks-{os.getpid()}"


_default_lock_dir = default_lock_dir


def run_preflight(conn: sqlite3.Connection, registry, *,
                  runtime_dir: str | Path | None = None,
                  sources_config=None) -> dict:
    """纯只读预检：不写 audit、不写 batch、不建目录、不执行外部进程或 HTTP、不改解析器注册表。

    缺失外部 CLI 或非法来源项只令 `status='degraded'`，绝不产生“零支出”含义。
    """
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    try:
        val = conn.execute("SELECT 1").fetchone()[0]
        add("db_select_1", val == 1, "select 1 ok")
    except sqlite3.Error as exc:
        add("db_select_1", False, f"sqlite error: {type(exc).__name__}")

    rules = getattr(registry, "rules", None)
    rules_count = len(rules) if isinstance(rules, list) else 0
    add("rules_registry", isinstance(rules, list) and rules_count > 0,
        f"rules_count={rules_count}")

    if runtime_dir is not None:
        rt = Path(runtime_dir).expanduser()
        cur = rt.resolve()
        while not cur.exists() and cur.parent != cur:
            cur = cur.parent
        add("runtime_dir_writable", cur.exists() and os.access(cur, os.W_OK),
            "nearest existing parent writable check")

    source_count = 0
    if sources_config is not None:
        try:
            specs = normalize_sources_pure(sources_config, runtime_dir=runtime_dir)
            source_count = len(specs)
            add("sources_config_valid", True, f"sources_count={source_count}")
            for spec in specs:
                sid = spec["source_id"]
                pk = (spec["source_type"], spec["parser_version"])
                add(f"parser:{sid}", is_parser_available(*pk), spec["parser_version"])
                if spec["kind"] == "lingguang_cli":
                    add(f"overlap:{sid}", spec["overlap_days"] == 0,
                        f"overlap_days={spec['overlap_days']}")
                    cli_ok = check_cli_path_available(spec["cli_path"])
                    add(f"cli_path:{sid}", cli_ok, "cli exists locally (not executed)")
                if spec["kind"] == "taobao_webbridge":
                    add(f"base_url:{sid}", _is_loopback_url(spec["base_url"]),
                        "loopback url check")
        except ValueError as exc:
            add("sources_config_valid", False, str(exc))

    open_gaps = 0
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "coverage_gap" in tables:
            open_gaps = int(conn.execute(
                "SELECT COUNT(*) FROM coverage_gap"
                " WHERE status IN ('open','refilling')").fetchone()[0])
    except sqlite3.Error:
        pass

    failed = [c["name"] for c in checks if not c["ok"]]
    return {
        "status": "ok" if not failed else "degraded",
        "checks": checks,
        "failed_checks": failed,
        "info": {
            "open_gaps": open_gaps,
            "rules_count": rules_count,
            "sources_count": source_count,
        },
    }


def _validate_replay_recovery_target(conn: sqlite3.Connection, trigger_type: str,
                                     target_batch_key: str, context) -> sqlite3.Row:
    """在锁内、run_batch 前校验重放/恢复目标批次（M-01、M-07）。"""
    row = conn.execute(
        "SELECT trigger_type, current_stage, checkpoint FROM batch"
        " WHERE batch_key=?", (target_batch_key,)).fetchone()
    if row is None:
        raise ValueError(f"目标批次不存在: {target_batch_key}")

    checkpoint = json.loads(row["checkpoint"] or "{}")
    if (row["trigger_type"] not in _PIPELINE_TRIGGER_TYPES
            or target_batch_key.startswith(("monthly-close:", "annual-close:"))
            or checkpoint.get("monthly_close") or checkpoint.get("annual_close")):
        raise ValueError("manual_replay/recovery 拒绝月结或年结内部派生批次")

    stage = row["current_stage"]
    if trigger_type == "manual_replay":
        if stage not in _REPLAYABLE_STAGES:
            raise ValueError(
                f"manual_replay 仅允许终态或 awaiting_feedback 批次，当前阶段 {stage} 不可重放")
    else:  # recovery
        collecting_resume = (
            stage in ("created", "collecting")
            or (stage == "failed" and checkpoint.get("resume_stage") == "collecting")
        )
        if collecting_resume and (context is None or not context.sources):
            raise ValueError(
                "recovery 目标处于 collecting 采集阶段，必须提供非空采集 context 才能恢复")
    return row


def _register_locked_source_gaps(conn: sqlite3.Connection, context,
                                 locked_out: list[str], collect_until: str) -> None:
    """为被来源锁跳过的来源登记未覆盖区间的开放缺口（幂等）。"""
    skipped = set(locked_out)
    for source in context.sources:
        if source.source_id not in skipped:
            continue
        cur = conn.execute(
            "SELECT capture_cursor FROM source_cursor"
            " WHERE source_id=? AND account_id=?",
            (source.source_id, source.account_id)).fetchone()
        cursor_val = cur["capture_cursor"] if cur is not None else None
        start = cursor_val or source.coverage_start
        end = collect_until
        if start < end:
            register_gap(conn, source_id=source.source_id,
                         account_id=source.account_id,
                         range_start=start, range_end=end,
                         reason="source_lock_busy")


def execute_trigger(conn: sqlite3.Connection, registry, trigger_type: str,
                    scheduled_at: str | datetime, *,
                    target_period: str | None = None,
                    merge_group: str | None = None,
                    context=None,
                    collect_until: str | None = None,
                    target_batch_key: str | None = None,
                    finalize: bool = False,
                    lock_dir=None,
                    lock_timeout: float = 5.0,
                    runtime_dir=None,
                    sources_config=None) -> dict:
    """执行本地触发。互斥锁在 DB 事务外持有，冲突抛 LockBusy 不写半批。"""
    if trigger_type not in TRIGGER_TYPES:
        raise ValueError(f"非法 trigger_type: {trigger_type}")
    sched_iso = _norm_iso(scheduled_at)

    if trigger_type == "preflight":
        pf = run_preflight(conn, registry, runtime_dir=runtime_dir,
                           sources_config=sources_config)
        return {"trigger_type": "preflight", "scheduled_at": sched_iso,
                "preflight": pf}

    # 锁前参数形状校验（纯参数，不查业务状态）
    if trigger_type == "manual_replay" and not target_batch_key:
        raise ValueError("manual_replay 必须提供 target_batch_key")
    if trigger_type == "recovery" and not target_batch_key and context is None:
        raise ValueError("recovery 未提供 target_batch_key 时缺少采集上下文，无法按游标补采")

    # 预先计算月结合并判断（与下方运行分支完全一致）及锁顺序列表
    monthly_plan = None
    monthly_is_merged = False
    if trigger_type == "monthly_close":
        monthly_plan = resolve_trigger_plan(
            "monthly_close", sched_iso, target_period=target_period,
            merge_group=merge_group, collect_until=collect_until)
        monthly_is_merged = bool(monthly_plan["merge_group"]) and (
            context is not None and bool(context.sources))

    # 计算互斥锁名（annual_close 固定先 12 月锁后年锁；合并月结先月封存锁后批次锁）
    if trigger_type == "annual_close":
        yr_plan = resolve_trigger_plan("annual_close", sched_iso,
                                       target_period=target_period)
        year_for_lock = yr_plan["target_period"]
        lock_names = [seal_lock_name(f"{year_for_lock}-12"),
                      seal_lock_name(year_for_lock)]
    elif trigger_type == "monthly_close":
        lock_names = [seal_lock_name(monthly_plan["target_period"])]
        if monthly_is_merged:
            lock_names.append(
                batch_lock_name(monthly_plan["collect_batch_key"]))
    else:
        lock_names = [lock_name_for_trigger(
            trigger_type, sched_iso, target_period=target_period,
            merge_group=merge_group, target_batch_key=target_batch_key,
            collect_until=collect_until)]

    # M-13：未显式传 lock_dir 时统一锚定 <数据库文件所在目录>/locks，不随 context/runtime_dir 漂移
    if lock_dir is not None:
        lk_dir = Path(lock_dir)
    else:
        lk_dir = _default_lock_dir(conn)

    with ExitStack() as stack:
        for lname in lock_names:
            lk = FileLock(lk_dir, lname)
            if not lk.acquire(conn=None, blocking=True, timeout=lock_timeout):
                raise LockBusy(f"触发互斥锁繁忙: {lname}")
            stack.callback(lk.release)

        # ---------------- 以下均在全部互斥锁内执行 ----------------
        if trigger_type == "weekly":
            plan = resolve_trigger_plan(
                "weekly", sched_iso, target_period=target_period,
                merge_group=merge_group, collect_until=collect_until)
            bk = plan["batch_key"]
            tp = plan["batch_target_period"]
            cu = plan["collect_until"]
            inner = run_batch(conn, bk, registry, trigger_type="weekly",
                              context=context, collect_until=cu, target_period=tp)
            audit(conn, action="schedule_trigger", result="weekly",
                  batch_id=bk,
                  decision=json.dumps({"scheduled_at": sched_iso,
                                       "target_period": tp}, ensure_ascii=False))
            return {"trigger_type": "weekly", "scheduled_at": sched_iso,
                    "batch_key": bk, "target_period": tp, "collect_until": cu,
                    "merge_group": plan["merge_group"], "batch": inner}

        if trigger_type == "monthly_close":
            plan = monthly_plan
            period = plan["target_period"]
            explicit_mg = bool(isinstance(merge_group, str) and merge_group)
            has_sources = context is not None and bool(context.sources)

            if explicit_mg and not has_sources:
                raise ValueError("显式 merge_group 的周月合并月结需要非空采集 context 与 sources")

            is_merged = monthly_is_merged
            out = {
                "trigger_type": "monthly_close", "scheduled_at": sched_iso,
                "target_period": period,
                "merge_group": plan["merge_group"] if is_merged else None,
                "collect_batch_key": None,
            }
            if is_merged:
                cbk = plan["collect_batch_key"]
                inner = run_batch(conn, cbk, registry, trigger_type="weekly",
                                  context=context,
                                  collect_until=plan["collect_until"],
                                  target_period=plan["collect_target_period"])
                out["collect_batch_key"] = cbk
                out["collect_batch"] = inner
                collecting = inner.get("collecting") or {}
                locked_out = collecting.get("locked_out") or []
                if locked_out:
                    _register_locked_source_gaps(
                        conn, context, locked_out, plan["collect_until"])
                    raise LockBusy(
                        f"周月合并采集来源被锁占用，已登记开放缺口: {sorted(set(locked_out))}")

            if finalize:
                close_res = finalize_monthly_close(
                    conn, registry, period=period, as_of_at=sched_iso)
            else:
                close_res = begin_monthly_close(
                    conn, registry, period=period, as_of_at=sched_iso)
            out["close"] = close_res
            audit(conn, action="schedule_trigger", result="monthly_close",
                  batch_id=out["collect_batch_key"] or f"monthly-close:{period}",
                  decision=json.dumps({"scheduled_at": sched_iso,
                                       "target_period": period,
                                       "finalize": bool(finalize)},
                                      ensure_ascii=False))
            return out

        if trigger_type == "annual_close":
            plan = resolve_trigger_plan("annual_close", sched_iso,
                                        target_period=target_period)
            year = plan["target_period"]
            dec_period = f"{year}-12"

            def dec_status() -> str | None:
                r = conn.execute(
                    "SELECT status FROM period_ledger WHERE period=?",
                    (dec_period,)).fetchone()
                return r[0] if r else None

            st = dec_status()
            if st == "closing":
                finalize_monthly_close(conn, registry, period=dec_period,
                                       as_of_at=sched_iso)
                st = dec_status()
            if st not in _SEALED_STATUSES:
                raise ValueError(
                    f"12 月未封存，年结未启动: {dec_period} 当前状态 {st or '未开始'}")

            if finalize:
                close_res = finalize_annual_close(
                    conn, registry, year=year, as_of_at=sched_iso)
            else:
                close_res = begin_annual_close(
                    conn, registry, year=year, as_of_at=sched_iso)
            audit(conn, action="schedule_trigger", result="annual_close",
                  batch_id=f"annual-close:{year}",
                  decision=json.dumps({"scheduled_at": sched_iso,
                                       "target_period": year,
                                       "finalize": bool(finalize)},
                                      ensure_ascii=False))
            return {"trigger_type": "annual_close", "scheduled_at": sched_iso,
                    "target_period": year, "close": close_res}

        if trigger_type == "manual_replay":
            row = _validate_replay_recovery_target(
                conn, "manual_replay", target_batch_key, context)
            persisted_tp = json.loads(row["checkpoint"] or "{}").get("target_period")
            inner = run_batch(conn, target_batch_key, registry,
                              trigger_type=row["trigger_type"], context=None,
                              collect_until=None, target_period=persisted_tp)
            audit(conn, action="schedule_trigger", result="manual_replay",
                  batch_id=target_batch_key,
                  decision=json.dumps({"scheduled_at": sched_iso,
                                       "persisted_trigger_type": row["trigger_type"]},
                                      ensure_ascii=False))
            return {"trigger_type": "manual_replay", "scheduled_at": sched_iso,
                    "target_batch_key": target_batch_key, "batch": inner}

        # recovery
        if target_batch_key:
            row = _validate_replay_recovery_target(
                conn, "recovery", target_batch_key, context)
            persisted_tp = (json.loads(row["checkpoint"] or "{}").get("target_period")
                            or target_period)
            inner = run_batch(conn, target_batch_key, registry,
                              trigger_type=row["trigger_type"], context=context,
                              collect_until=collect_until,
                              target_period=persisted_tp)
            audit(conn, action="schedule_trigger", result="recovery",
                  batch_id=target_batch_key,
                  decision=json.dumps({"scheduled_at": sched_iso,
                                       "mode": "existing_batch"}, ensure_ascii=False))
            return {"trigger_type": "recovery", "scheduled_at": sched_iso,
                    "target_batch_key": target_batch_key, "batch": inner}

        bk = deterministic_batch_key("recovery", sched_iso, target_period,
                                     merge_group or "")
        cu = collect_until or sched_iso[:10]
        tp = target_period or cu[:7]
        inner = run_batch(conn, bk, registry, trigger_type="recovery",
                          context=context, collect_until=cu, target_period=tp)
        audit(conn, action="schedule_trigger", result="recovery",
              batch_id=bk,
              decision=json.dumps({"scheduled_at": sched_iso,
                                   "mode": "cursor_gap_refill"}, ensure_ascii=False))
        return {"trigger_type": "recovery", "scheduled_at": sched_iso,
                "batch_key": bk, "target_period": tp, "batch": inner}
