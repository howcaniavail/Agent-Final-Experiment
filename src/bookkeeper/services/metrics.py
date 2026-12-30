"""运行指标重算（M8）：只读 SELECT 聚合计数，不输出任何业务隐私明细。"""
from __future__ import annotations

import sqlite3


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


def _group_counts(conn: sqlite3.Connection, table: str, column: str) -> dict[str, int]:
    rows = conn.execute(
        f"SELECT {column} AS k, COUNT(*) AS c FROM {table}"
        f" GROUP BY {column} ORDER BY {column}"
    ).fetchall()
    out: dict[str, int] = {}
    for r in rows:
        key = str(r[0])
        out[key] = out.get(key, 0) + int(r[1])
    return out


def _scalar_count(conn: sqlite3.Connection, sql: str) -> int:
    row = conn.execute(sql).fetchone()
    return int(row[0]) if row else 0


def compute_metrics(conn: sqlite3.Connection) -> dict:
    """从数据库表与 audit_record 纯 SELECT 重算运行计数。

    只返回计数与状态/类型枚举分布；不读取或返回商户、商品、金额、账户等明细。
    空库（含未建表的空白连接）返回 0 / 空 dict，重复调用结果一致。
    """
    existing = _tables(conn)

    def grouped(table: str, col: str) -> dict[str, int]:
        if table not in existing:
            return {}
        return _group_counts(conn, table, col)

    def count(table: str, where: str = "") -> int:
        if table not in existing:
            return 0
        sql = f"SELECT COUNT(*) FROM {table}" + (f" WHERE {where}" if where else "")
        return _scalar_count(conn, sql)

    by_rt = grouped("observation", "record_type")
    obs_total = sum(by_rt.values())

    return {
        "observations": {
            "total": obs_total,
            "by_record_type": by_rt,
        },
        "events_by_status": grouped("economic_event", "status"),
        "entries_by_type": grouped("ledger_entry", "entry_type"),
        "refund_allocations": count("refund_allocation"),
        "issues_by_status": grouped("issue", "status"),
        "fallback_issues": count("issue", "fallback_record IS NOT NULL"),
        "batches_by_trigger_type": grouped("batch", "trigger_type"),
        "batches_by_stage": grouped("batch", "current_stage"),
        "batches_by_result": (
            _group_counts(conn, "batch", "COALESCE(result, 'null')")
            if "batch" in existing else {}),
        "captures_by_status": grouped("capture_record", "capture_status"),
        "parse_runs_by_status": grouped("parse_run", "status"),
        "coverage_gaps_by_status": grouped("coverage_gap", "status"),
        "external_queries_by_status": grouped("external_query", "status"),
        "audit_actions": grouped("audit_record", "action"),
    }
