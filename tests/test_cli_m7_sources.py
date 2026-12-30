"""M7/M8 CLI 离线接线测试：全部走真实子进程 + 合成 mock 场景，无网络/外部 CLI。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from bookkeeper.config import PROJECT_ROOT, Profile
from bookkeeper.services.locks import FileLock, seal_lock_name
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate

R_START = "2026-12-01"
R_END = "2026-12-15"


def _env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    return env


def run_cli(*args: str, timeout: int = 40) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "bookkeeper.cli.main", *args],
        cwd=PROJECT_ROOT, env=_env(), text=True,
        capture_output=True, timeout=timeout)


def _json_out(proc: subprocess.CompletedProcess) -> dict:
    text = proc.stdout.strip()
    start = text.index("{")
    return json.loads(text[start:])


def _make_mock_lg_setup(tmp_path: Path, *, merchant: str = "合成超市",
                        range_pair=(R_START, R_END)) -> tuple[Path, Path]:
    cfg_dir = tmp_path / "m7_cfg"
    cfg_dir.mkdir(exist_ok=True)
    scen = {
        "queries": [{
            "range": list(range_pair),
            "answer": {
                "status": "ok",
                "declared_count": 1,
                "source_total_minor": 5000,
                "records": [{
                    "tx_id": "cli-tx-001", "merchant": merchant,
                    "product": "超市采买",
                    "paid_at": "2026-12-06T10:00:00+08:00",
                    "paid_amount_minor": 5000,
                    "consumption_kind": "ordinary_consumption",
                    "merchant_order_no": "cli-mo-001",
                }],
            },
        }]
    }
    (cfg_dir / "lg_scenario.json").write_text(
        json.dumps(scen, ensure_ascii=False), encoding="utf-8")
    sources = {
        "sources": [{
            "kind": "mock_lingguang",
            "source_id": "mock_lg_cli",
            "account_id": "acc-cli-1",
            "coverage_start": range_pair[0],
            "scenario_path": "lg_scenario.json",
        }]
    }
    cfg_path = cfg_dir / "sources.json"
    cfg_path.write_text(json.dumps(sources, ensure_ascii=False), encoding="utf-8")
    return cfg_path, tmp_path / "m7_runtime"


def _count(db: Path, table: str) -> int:
    c = sqlite3.connect(db)
    try:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        c.close()


def test_cli_help_position_arguments_and_new_options():
    for args, needles in [
        (("--help",), ["run-batch", "schedule", "metrics"]),
        (("schedule", "--help"), ["preflight", "trigger"]),
        (("run-batch", "--help"), ["--sources-config", "--runtime-dir",
                                  "--collect-until"]),
        (("schedule", "preflight", "--help"), ["--sources-config", "--db"]),
        (("schedule", "trigger", "--help"), ["TRIGGER_TYPE", "--scheduled-at",
                                            "--batch-key", "--lock-timeout",
                                            "--merge-group"]),
        (("metrics", "--help"), ["--db"]),
    ]:
        proc = run_cli(*args)
        assert proc.returncode == 0, proc.stderr
        for n in needles:
            assert n in proc.stdout


def test_run_batch_default_path_unchanged_and_replay(tmp_path):
    db = tmp_path / "default.db"
    p1 = run_cli("run-batch", "weekly-2026-W50-cli", "--profile", "course",
                 "--db", str(db))
    assert p1.returncode == 0, p1.stderr
    d1 = _json_out(p1)
    assert d1["replay"] is False and d1["result"] == "completed"

    p2 = run_cli("run-batch", "weekly-2026-W50-cli", "--profile", "course",
                 "--db", str(db))
    assert p2.returncode == 0
    assert _json_out(p2)["replay"] is True


def test_run_batch_sources_config_mock_scenario_and_errors(tmp_path):
    cfg_path, rt = _make_mock_lg_setup(tmp_path)
    db = tmp_path / "src.db"

    # 缺 --runtime-dir / --collect-until / --db 均拒绝（退出码 2）
    for args in [
        ("run-batch", "b1", "--sources-config", str(cfg_path),
         "--db", str(db), "--collect-until", R_END),
        ("run-batch", "b1", "--sources-config", str(cfg_path),
         "--db", str(db), "--runtime-dir", str(rt)),
        ("run-batch", "b1", "--sources-config", str(cfg_path),
         "--runtime-dir", str(rt), "--collect-until", R_END),
        # 未给 --sources-config 而给 --runtime-dir / --collect-until → BadParameter
        ("run-batch", "b1", "--db", str(db), "--runtime-dir", str(rt)),
        ("run-batch", "b1", "--db", str(db), "--collect-until", R_END),
    ]:
        p = run_cli(*args)
        assert p.returncode == 2, (args, p.stdout, p.stderr)

    # 正常运行（mock scenario 文件离线跑通）
    ok_args = ("run-batch", "m7-cli-b1", "--sources-config", str(cfg_path),
               "--db", str(db), "--runtime-dir", str(rt),
               "--collect-until", R_END, "--target-period", "2026-12")
    p1 = run_cli(*ok_args)
    assert p1.returncode == 0, p1.stdout + p1.stderr
    d1 = _json_out(p1)
    assert d1["result"] == "completed", d1
    assert "collecting" in d1
    assert _count(db, "ledger_entry") == 1

    p2 = run_cli(*ok_args)
    assert p2.returncode == 0
    assert _json_out(p2)["replay"] is True
    assert _count(db, "ledger_entry") == 1
    assert _count(db, "observation") == 1

    # 装配配置错误 → JSON error + 退出码 2（不泄漏秘密值）
    bad_cfg = tmp_path / "bad_sources.json"
    bad_cfg.write_text(json.dumps({"sources": [{
        "kind": "lingguang_cli", "account_id": "a", "coverage_start": R_START,
        "cookie": "SECRET-LEAK-MARKER-999",
    }]}), encoding="utf-8")
    pb = run_cli("run-batch", "m7-bad", "--sources-config", str(bad_cfg),
                 "--db", str(db), "--runtime-dir", str(tmp_path / "rt_bad"),
                 "--collect-until", R_END)
    assert pb.returncode == 2
    bd = _json_out(pb)
    assert bd["status"] == "error"
    assert "SECRET-LEAK-MARKER-999" not in pb.stdout
    assert "SECRET-LEAK-MARKER-999" not in pb.stderr


def test_schedule_preflight_readonly_and_missing_db_never_created(tmp_path):
    missing = tmp_path / "never_created.db"
    p_missing = run_cli("schedule", "preflight", "--db", str(missing))
    assert p_missing.returncode == 2
    assert _json_out(p_missing)["status"] == "error"
    assert not missing.exists()

    db = tmp_path / "pre.db"
    c = connect(db)
    migrate(c)
    c.close()
    audits_before = _count(db, "audit_record")

    cfg_path, rt = _make_mock_lg_setup(tmp_path)
    rt.mkdir(mode=0o700, exist_ok=True)
    ok = run_cli("schedule", "preflight", "--db", str(db),
                 "--sources-config", str(cfg_path), "--runtime-dir", str(rt))
    assert ok.returncode == 0, ok.stderr
    body = _json_out(ok)
    assert body["status"] == "ok", body
    assert body["failed_checks"] == []
    assert isinstance(body["info"]["open_gaps"], int)
    assert _count(db, "audit_record") == audits_before

    # 缺失的外部 CLI 只让 preflight 为 degraded，退出码仍为 0
    lg_cfg = tmp_path / "lg_missing_cli.json"
    lg_cfg.write_text(json.dumps({"sources": [{
        "kind": "lingguang_cli", "account_id": "a1", "coverage_start": R_START,
        "cli_path": "no-such-lingguang-binary-xyz-98765",
    }]}), encoding="utf-8")
    deg = run_cli("schedule", "preflight", "--db", str(db),
                  "--sources-config", str(lg_cfg), "--runtime-dir", str(rt))
    assert deg.returncode == 0, deg.stderr
    dbody = _json_out(deg)
    assert dbody["status"] == "degraded"
    assert any("cli_path" in name for name in dbody["failed_checks"])
    assert _count(db, "audit_record") == audits_before


def test_metrics_cli_readonly_counts_and_missing_db(tmp_path):
    missing = tmp_path / "no_metrics_db.db"
    p0 = run_cli("metrics", "--db", str(missing))
    assert p0.returncode == 2
    assert _json_out(p0)["status"] == "error"
    assert not missing.exists()

    db = tmp_path / "m.db"
    c = connect(db)
    migrate(c)
    c.close()
    p1 = run_cli("metrics", "--db", str(db))
    assert p1.returncode == 0, p1.stderr
    m1 = _json_out(p1)
    assert m1["observations"]["total"] == 0
    assert m1["refund_allocations"] == 0
    assert m1["fallback_issues"] == 0
    assert m1["entries_by_type"] == {}

    cfg_path, rt = _make_mock_lg_setup(tmp_path)
    pr = run_cli("run-batch", "m7-metric-b", "--sources-config", str(cfg_path),
                 "--db", str(db), "--runtime-dir", str(rt),
                 "--collect-until", R_END)
    assert pr.returncode == 0, pr.stderr
    p2 = run_cli("metrics", "--db", str(db))
    m2 = _json_out(p2)
    assert m2["observations"]["total"] == 1
    assert m2["observations"]["by_record_type"] == {"payment": 1}
    assert m2["entries_by_type"] == {"expense": 1}
    assert m2["batches_by_trigger_type"] == {"weekly": 1}


def test_schedule_trigger_various_types_and_error_exits(tmp_path):
    db = tmp_path / "trig.db"
    cfg_path, rt = _make_mock_lg_setup(tmp_path)

    # 不存在 --db 时 trigger 用 _conn 初始化本地库（显式 --db 且不碰默认库）
    p_pre = run_cli("schedule", "trigger", "preflight",
                    "--scheduled-at", "2026-12-15T09:00:00+08:00",
                    "--db", str(db))
    assert p_pre.returncode == 0, p_pre.stdout + p_pre.stderr
    d_pre = _json_out(p_pre)
    assert d_pre["trigger_type"] == "preflight"
    assert d_pre["preflight"]["status"] in ("ok", "degraded")

    p_w = run_cli("schedule", "trigger", "weekly",
                  "--scheduled-at", "2026-12-15T09:00:00+08:00",
                  "--db", str(db), "--sources-config", str(cfg_path),
                  "--runtime-dir", str(rt), "--collect-until", R_END)
    assert p_w.returncode == 0, p_w.stdout + p_w.stderr
    d_w = _json_out(p_w)
    assert d_w["trigger_type"] == "weekly"
    batch_key = d_w["batch"]["batch_key"] if "batch" in d_w else d_w["batch_key"]
    assert _count(db, "ledger_entry") == 1

    p_mr = run_cli("schedule", "trigger", "manual_replay",
                   "--scheduled-at", "2026-12-16T09:00:00+08:00",
                   "--db", str(db), "--batch-key", batch_key)
    assert p_mr.returncode == 0, p_mr.stdout + p_mr.stderr
    assert _json_out(p_mr)["batch"]["replay"] is True
    assert _count(db, "ledger_entry") == 1

    # 月结 --period 映射 target_period，--finalize/--no-finalize 可用
    p_mc = run_cli("schedule", "trigger", "monthly_close",
                   "--scheduled-at", "2026-12-15T09:00:00+08:00",
                   "--period", "2026-11", "--no-finalize",
                   "--db", str(db), "--runtime-dir", str(rt))
    assert p_mc.returncode == 0, p_mc.stdout + p_mc.stderr
    assert _json_out(p_mc)["target_period"] == "2026-11"

    # 各类错误：退出码 2 + 脱敏 JSON
    err_cases = [
        ("schedule", "trigger", "bogus_trigger",
         "--scheduled-at", "2026-12-15T09:00:00+08:00", "--db", str(db)),
        ("schedule", "trigger", "weekly",
         "--scheduled-at", "not-a-time", "--db", str(db)),
        ("schedule", "trigger", "manual_replay",
         "--scheduled-at", "2026-12-15T09:00:00+08:00", "--db", str(db)),
        ("schedule", "trigger", "manual_replay",
         "--scheduled-at", "2026-12-15T09:00:00+08:00", "--db", str(db),
         "--batch-key", "no-such-batch-xyz"),
    ]
    for args in err_cases:
        p = run_cli(*args)
        assert p.returncode == 2, (args, p.returncode, p.stdout, p.stderr)
        assert _json_out(p)["status"] == "error"

    # Click 层缺少必填选项：退出码同为 2（用法错误走标准 stderr，不进业务异常分支）
    p_missing = run_cli("schedule", "trigger", "manual_replay", "--db", str(db))
    assert p_missing.returncode == 2

    # 有 --sources-config 缺 --runtime-dir 拒绝
    p_nort = run_cli("schedule", "trigger", "weekly",
                     "--scheduled-at", "2026-12-15T09:00:00+08:00",
                     "--db", str(db), "--sources-config", str(cfg_path))
    assert p_nort.returncode == 2


def test_schedule_trigger_lock_busy_json_exit_2(tmp_path):
    from bookkeeper.services.scheduling import lock_name_for_trigger

    db = tmp_path / "lock.db"
    c = connect(db)
    migrate(c)
    c.close()
    rt = tmp_path / "rt_lock"
    lock_dir = db.parent / "locks"
    lock_dir.mkdir(parents=True)
    sched = "2026-12-15T09:00:00+08:00"
    lock_name = lock_name_for_trigger(
        "weekly", sched, target_period="2026-12", merge_group="")
    held = FileLock(lock_dir, lock_name)
    assert held.acquire()
    try:
        p = run_cli("schedule", "trigger", "weekly",
                    "--scheduled-at", sched, "--period", "2026-12",
                    "--db", str(db), "--runtime-dir", str(rt),
                    "--lock-timeout", "0.2")
        assert p.returncode == 2, (p.stdout, p.stderr)
        assert _json_out(p)["status"] == "error"
        assert _count(db, "batch") == 0  # 锁冲突无半批写入
    finally:
        held.release()


def test_m03_cli_run_batch_sources_config_batch_lock_busy(tmp_path):
    from bookkeeper.services.scheduling import batch_lock_name

    cfg_path, rt = _make_mock_lg_setup(tmp_path)
    db = tmp_path / "cli_batch_lock.db"
    bkey = "m7-cli-batch-lock-b1"
    lock_dir = db.parent / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    held = FileLock(lock_dir, batch_lock_name(bkey))
    assert held.acquire()
    try:
        p = run_cli("run-batch", bkey, "--sources-config", str(cfg_path),
                    "--db", str(db), "--runtime-dir", str(rt),
                    "--collect-until", R_END)
        assert p.returncode == 2, (p.stdout, p.stderr)
        assert _json_out(p)["status"] == "error"
        assert _count(db, "batch") == 0
    finally:
        held.release()

    # 释放后可正常执行
    p2 = run_cli("run-batch", bkey, "--sources-config", str(cfg_path),
                 "--db", str(db), "--runtime-dir", str(rt),
                 "--collect-until", R_END)
    assert p2.returncode == 0, p2.stdout + p2.stderr
    assert _count(db, "batch") == 1
