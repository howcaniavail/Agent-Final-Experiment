"""字段字典 ↔ SQLite Schema 符合性校验（路线 b 的防漂移机制）。

校验内容：
1. 字段字典中每个核心对象都有对应表；
2. 字典中每个标量必备字段在表中有对应列（map/list 字段落 JSON 文本列）；
3. 关键枚举值集合与字典一致。
任何漂移 → ConformanceError，由测试转为失败。
"""
from __future__ import annotations

import sqlite3

import yaml

from bookkeeper.config import SPEC_DIR

# 字典对象 → 表名（对象拆分或合并时在此显式登记设计决策）
OBJECT_TABLE = {
    "evidence": "evidence",
    "observation": "observation",
    "economic_event": "economic_event",
    "ledger_entry": "ledger_entry",
    "refund_allocation": "refund_allocation",
    "issue": "issue",
    "batch": "batch",
    "period_ledger": "period_ledger",
    "source_coverage": "source_coverage",
    "source_cursor": "source_cursor",
    "audit_record": "audit_record",
    # v1.1.0（M2）
    "capture_record": "capture_record",
    "external_query": "external_query",
    "coverage_gap": "coverage_gap",
    # v1.2.0（M3）
    "parse_run": "parse_run",
    "classification_precedent": "classification_precedent",
    "source_coverage_contract": "source_coverage_contract",
    # v1.4.0（M5A）
    "report_snapshot": "report_snapshot",
    # v1.5.0（M6A；MD/规则/基线仅登记结构，不实现业务）
    "visual_asset": "visual_asset",
    "visual_attempt": "visual_attempt",
    "visual_pair": "visual_pair",
    "import_document": "import_document",
    "import_record": "import_record",
    "imported_rule": "imported_rule",
    "initialization_baseline": "initialization_baseline",
}

# 对象生命周期登记（v1.2.0）：旧表原样保留但不读不写，
# 语义由新对象承载（M3 实施设计 §4.4，用户 2026-12-29 确认）
OBJECT_LIFECYCLE = {
    "source_coverage": "superseded_by source_coverage_contract (v1.2.0)；"
                       "旧表原样保留为历史遗物，不读、不写、不 DROP",
}

# 字典字段名与列名不同/由关联表承载的显式豁免（每个豁免必须写明原因）
FIELD_EXEMPTIONS = {
    ("economic_event", "linked_observations"): "由 event_observation 关联表承载",
    ("batch", "platform_status"): "JSON 列同名存在，仅示例豁免格式",
}

# 关键枚举：字典枚举名 → (表, 列)
ENUM_CHECKS = {
    "amount_status": ("economic_event", "amount_status"),
    "coverage_status": ("source_coverage_contract", "coverage_status"),
    # v1.2.0（M3-006）
    "parse_run_status": ("parse_run", "status"),
    "precedent_scope": ("classification_precedent", "scope"),
    "precedent_status": ("classification_precedent", "status"),
    # v1.5.0（M6A）
    "visual_decode_status": ("visual_asset", "decode_status"),
    "visual_attempt_status": ("visual_attempt", "status"),
    "visual_review_status": ("visual_attempt", "review_status"),
    "visual_pair_status": ("visual_pair", "status"),
    "import_commit_status": ("import_record", "commit_status"),
    "imported_rule_status": ("imported_rule", "status"),
    "initialization_baseline_status": ("initialization_baseline", "status"),
}


class ConformanceError(AssertionError):
    pass


def _load_dictionary() -> dict:
    with open(SPEC_DIR / "field_dictionary.yaml", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def check_conformance(conn: sqlite3.Connection) -> None:
    dictionary = _load_dictionary()
    errors: list[str] = []

    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    for obj, table in OBJECT_TABLE.items():
        if obj not in dictionary["objects"]:
            errors.append(f"OBJECT_TABLE 登记了字典中不存在的对象: {obj}")
            continue
        if table not in tables:
            errors.append(f"字典对象 {obj} 缺少对应表 {table}")
            continue
        columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for field, spec in dictionary["objects"][obj]["fields"].items():
            if (obj, field) in FIELD_EXEMPTIONS:
                continue
            if field not in columns:
                errors.append(f"{obj}.{field} 在表 {table} 中无对应列")

    for enum_name, (table, column) in ENUM_CHECKS.items():
        spec = dictionary["enums"][enum_name]
        values = spec["values"] if isinstance(spec, dict) else spec
        rows = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        ddl = rows[0] if rows else ""
        # ledger_entry.amount_status 只允许 confirmed/estimated（子集）
        allowed = set(values)
        if table == "ledger_entry" and column == "amount_status":
            allowed = {"confirmed", "estimated"}
        for v in allowed:
            if v not in ddl:
                errors.append(f"{table}.{column} 的 CHECK 约束缺少枚举值 {v}")

    if errors:
        raise ConformanceError("\n".join(errors))
