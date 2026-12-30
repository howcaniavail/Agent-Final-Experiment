"""规则注册表加载与确定性规则匹配。

规则来源为 rules/registry/*.yaml（M0 冻结基线），不硬编码个人特例；
course 与 personal 注册表分别加载，互不串用。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from copy import deepcopy
import hashlib
import json
import sqlite3

import yaml

from bookkeeper.config import REGISTRY_DIR, Profile


@dataclass
class Registry:
    profile: Profile
    version: str
    categories: dict[str, str]           # category_id -> name（含收入）
    category_direction: dict[str, str]   # category_id -> expense/income
    reserved: list[str]
    rules: list[dict] = field(default_factory=list)
    fallback_targets: dict[str, str] = field(default_factory=dict)

    def category_exists(self, category_id: str) -> bool:
        return category_id in self.categories or category_id in self.reserved


def load_registry(profile: Profile) -> Registry:
    with open(REGISTRY_DIR / f"{profile.value}.yaml", encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    cats: dict[str, str] = {}
    direction: dict[str, str] = {}
    for d in ("expense", "income"):
        for c in doc.get("categories", {}).get(d, []) or []:
            cats[c["category_id"]] = c["name"]
            direction[c["category_id"]] = d
    active_rules = [
        r for r in doc.get("rules", []) if r.get("status") == "active"
    ]
    active_rules.sort(key=lambda r: -r.get("priority", 0))
    return Registry(
        profile=profile,
        version=doc.get("version", "unknown"),
        categories=cats,
        category_direction=direction,
        reserved=list(doc.get("categories", {}).get("reserved", [])),
        rules=active_rules,
        fallback_targets=doc.get("fallback_targets", {}),
    )


def _text_of(normalized: dict) -> str:
    parts = []
    for key in ("merchant", "product", "remark", "title", "category_hint"):
        v = normalized.get(key)
        if v and v != "unknown":
            parts.append(str(v))
    return " ".join(parts)


def match_rule(registry: Registry, normalized: dict, *,
               as_of_date: str | None = None) -> dict | None:
    """按优先级匹配分类规则；仅 imported 规则要求显式业务日期。"""
    text = _text_of(normalized)
    if not text:
        return None
    for rule in registry.rules:
        if rule.get("rule_type") != "classification":
            continue
        if rule.get("_imported"):
            if as_of_date is None:
                continue
            if not (rule["effective_start"] <= as_of_date
                    <= rule["effective_end"]):
                continue
            scope = rule.get("platform_scope")
            if scope:
                platforms = scope if isinstance(scope, list) else [scope]
                if normalized.get("platform") not in platforms:
                    continue
            # imported 规则字段之间严格隔离：非空字段组之间 AND，组内关键词 OR。
            groups = []
            for field, condition_key in (
                    ("product", "product_conditions"),
                    ("merchant", "merchant_conditions"),
                    ("remark", "remark_conditions")):
                conditions = rule.get(condition_key) or []
                if conditions:
                    value = normalized.get(field)
                    text_value = "" if value in (None, "unknown") else str(value)
                    groups.append(any(str(condition) in text_value
                                      for condition in conditions))
            if groups and all(groups):
                return rule
            continue
        conds = (
            (rule.get("product_conditions") or [])
            + (rule.get("merchant_conditions") or [])
            + (rule.get("remark_conditions") or []))
        if any(str(c) in text for c in conds):
            return rule
    return None


def _imported_manifest(rows: list[sqlite3.Row], base_version: str) -> dict:
    manifest = {
        "base_version": base_version,
        "overlays": [{"overlay_seq": row["overlay_seq"],
                      "rule_id": row["rule_id"],
                      "rule_version": row["rule_version"],
                      "payload_hash": row["payload_hash"]} for row in rows],
    }
    canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    manifest["ruleset_hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return manifest


def with_imported_rules(conn: sqlite3.Connection, registry: Registry, *,
                        manifest: dict | None = None,
                        max_seq: int | None = None) -> Registry:
    """解析当前或精确历史 overlay；空覆盖严格保持基础版本与顺序。"""
    base_version = getattr(registry, "_base_registry_version", registry.version)
    if manifest is not None and manifest.get("base_version") != base_version:
        raise ValueError("imported_ruleset_base_version_mismatch")
    if manifest is None:
        query = "SELECT * FROM imported_rule WHERE profile=? AND status='active'"
        params: list = [registry.profile.value]
        if max_seq is not None:
            query += " AND overlay_seq<=?"
            params.append(max_seq)
        query += " ORDER BY overlay_seq"
        rows = conn.execute(query, params).fetchall()
    else:
        rows = []
        for item in manifest.get("overlays", []):
            row = conn.execute(
                "SELECT * FROM imported_rule WHERE profile=? AND rule_id=?"
                " AND rule_version=? AND payload_hash=? AND overlay_seq=?",
                (registry.profile.value, item["rule_id"], item["rule_version"],
                 item["payload_hash"], item["overlay_seq"])).fetchone()
            if row is None:
                raise ValueError("imported_ruleset_manifest_row_missing")
            rows.append(row)
        expected = _imported_manifest(rows, base_version)
        if manifest.get("ruleset_hash") != expected["ruleset_hash"]:
            raise ValueError("imported_ruleset_manifest_hash_mismatch")
    independent = replace(
        registry, categories=deepcopy(registry.categories),
        category_direction=deepcopy(registry.category_direction),
        reserved=list(registry.reserved), rules=deepcopy(registry.rules),
        fallback_targets=deepcopy(registry.fallback_targets))
    effective_manifest = _imported_manifest(rows, base_version)
    independent._base_registry_version = base_version
    independent._ruleset_manifest = deepcopy(effective_manifest)
    if not rows:
        return independent
    overlays = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        conditions = payload["conditions"]
        overlays.append({
            "rule_id": row["rule_id"], "rule_type": "classification",
            "product_conditions": list(conditions.get("product", [])),
            "merchant_conditions": list(conditions.get("merchant", [])),
            "remark_conditions": list(conditions.get("remark", [])),
            "target_category": payload["target_category_id"],
            "priority": payload["priority"],
            "effective_start": payload["effective_start"],
            "effective_end": payload["effective_end"],
            "platform_scope": payload.get("platform_scope"),
            "rule_version": row["rule_version"],
            "overlay_seq": row["overlay_seq"], "_imported": True,
        })
    independent.rules.extend(overlays)
    independent.rules.sort(key=lambda rule: -rule.get("priority", 0))
    independent.version = (
        f"{base_version}+imported:{effective_manifest['ruleset_hash'][:16]}")
    return independent


def current_imported_ruleset_manifest(
        conn: sqlite3.Connection, registry: Registry) -> dict:
    """返回当前 active 集合的完整可重放 manifest，不修改数据库。"""
    base_version = getattr(registry, "_base_registry_version", registry.version)
    rows = conn.execute(
        "SELECT * FROM imported_rule WHERE profile=? AND status='active'"
        " ORDER BY overlay_seq", (registry.profile.value,)).fetchall()
    return _imported_manifest(rows, base_version)


def effective_registry(conn: sqlite3.Connection, registry: Registry) -> Registry:
    """业务入口只解析一次；向下游传递时已解析副本保持不可变。"""
    if getattr(registry, "_ruleset_manifest", None) is not None:
        return registry
    return with_imported_rules(conn, registry)


def registry_for_batch(conn: sqlite3.Connection, registry: Registry, *,
                       batch_key: str, freeze: bool = False) -> Registry:
    """按原批次 manifest 重建；首次冻结的读写在同一事务内完成。"""
    if getattr(registry, "_ruleset_manifest", None) is not None:
        return registry
    owns_transaction = freeze and not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT current_stage,checkpoint FROM batch WHERE batch_key=?",
            (batch_key,)).fetchone()
        if row is None:
            raise ValueError("batch_not_found")
        checkpoint = json.loads(row["checkpoint"] or "{}")
        manifest = checkpoint.get("imported_ruleset_manifest")
        if manifest is not None:
            effective = with_imported_rules(conn, registry, manifest=manifest)
        elif row["current_stage"] in {"completed", "completed_with_open_issues"}:
            # M6 前终态没有 manifest，重放只能保持原基础行为。
            effective = with_imported_rules(conn, registry, max_seq=0)
        else:
            effective = with_imported_rules(conn, registry)
            if freeze:
                checkpoint["imported_ruleset_manifest"] = deepcopy(
                    effective._ruleset_manifest)
                conn.execute(
                    "UPDATE batch SET checkpoint=? WHERE batch_key=?",
                    (json.dumps(checkpoint, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":")), batch_key))
        if owns_transaction:
            conn.execute("COMMIT")
        return effective
    except BaseException:
        if owns_transaction and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
