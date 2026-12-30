"""M5A 追加式调整内核。

只实现跨期退款调整与已 posted 重分类；周报、月结、年结及年结首次
入账不属于本模块。金额均为整数分：跨期调整为正，重分类恒为 0。
"""
from __future__ import annotations

import json
import re
import sqlite3

from bookkeeper.domain.enums import ClassificationStatus, EventStatus
from bookkeeper.services.helpers import audit
from bookkeeper.services.posting import PostingConflictError, write_entry
from bookkeeper.services.rules import Registry

_PERIOD = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _original_v0(conn: sqlite3.Connection, event_id: str,
                 entry_id: str | None = None) -> sqlite3.Row | None:
    """返回唯一合法不可变 v0 基准，不为年结事项虚构 expense。"""
    sql = (
        "SELECT * FROM ledger_entry WHERE event_id=?"
        " AND entry_type IN ('expense','annual_settlement_adjustment')"
        " AND adjustment_version=0"
    )
    params: list[str] = [event_id]
    if entry_id is not None:
        sql += " AND entry_id=?"
        params.append(entry_id)
    rows = conn.execute(sql + " ORDER BY entry_id", params).fetchall()
    return rows[0] if len(rows) == 1 else None


def _next_version(conn: sqlite3.Connection, event_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(adjustment_version),0)+1 AS v"
        " FROM ledger_entry WHERE event_id=?", (event_id,),
    ).fetchone()
    return row["v"]


def append_adjustment(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    event_id: str,
    entry_type: str,
    amount_minor: int,
    accounting_period: str,
    origin_period: str,
    adjustment_version: int,
    adjustment_of: str | None,
    category_id: str,
    recognition_basis: str,
    amount_status: str = "confirmed",
    currency: str | None = None,
    manage_transaction: bool = True,
) -> str:
    """追加一条 M5A 调整；显式版本重放执行完整意图校验。

    新版本的版本号必须恰好为原事项 MAX(version)+1。adjustment_of
    必须指向同事项不可变 expense v0。事务由 manage_transaction 控制；
    False 时调用方必须已提供写事务，审计与分录同事务提交。
    """
    if manage_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        if entry_type not in ("cross_period_adjustment", "reclass_adjustment"):
            raise ValueError(f"M5A 不支持的调整类型: {entry_type}")
        if not _PERIOD.fullmatch(accounting_period):
            raise ValueError(f"非法入账周期: {accounting_period}")
        if not _PERIOD.fullmatch(origin_period):
            raise ValueError(f"非法原经济周期: {origin_period}")
        if adjustment_version < 1:
            raise ValueError("M5A 调整版本必须 >= 1")
        if not adjustment_of:
            raise ValueError("调整必须指向原 expense v0")
        if entry_type == "cross_period_adjustment" and amount_minor <= 0:
            raise ValueError("跨期调整金额必须为正整数分")
        if entry_type == "reclass_adjustment" and amount_minor != 0:
            raise ValueError("重分类调整金额必须为 0")
        if amount_status not in ("confirmed", "estimated"):
            raise ValueError(f"非法调整金额状态: {amount_status}")
        if not registry.category_exists(category_id):
            raise ValueError(f"非法调整类目: {category_id}")
        event = conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
        ).fetchone()
        if event is None or event["status"] != EventStatus.POSTED.value:
            raise ValueError(f"调整仅允许已 posted 原事项: {event_id}")
        original = _original_v0(conn, event_id, adjustment_of)
        if original is None:
            raise ValueError("adjustment_of 不是同事项合法 expense／annual v0")
        if origin_period != event["origin_period"] or \
                origin_period != original["origin_period"]:
            raise ValueError("调整原经济周期与事项／原 v0 不一致")
        if entry_type == "reclass_adjustment" and \
                accounting_period != original["accounting_period"]:
            raise ValueError("重分类入账周期必须沿用原 v0 入账周期")
        posting_key = (
            f"{event_id}:{entry_type}:{accounting_period}:{adjustment_version}")
        existing = conn.execute(
            "SELECT entry_id FROM ledger_entry WHERE posting_key=?",
            (posting_key,),
        ).fetchone()
        if existing is None and adjustment_version != _next_version(conn, event_id):
            raise ValueError(
                f"调整版本不是原事项下一版本: {adjustment_version}")
        entry_id = write_entry(
            conn, event_id=event_id, entry_type=entry_type,
            category_id=category_id, registry=registry,
            adjustment_version=adjustment_version,
            adjustment_of=adjustment_of, amount_minor=amount_minor,
            currency=currency or event["currency"],
            accounting_period=accounting_period, origin_period=origin_period,
            amount_status=amount_status, recognition_basis=recognition_basis,
            manage_transaction=False,
        )
        if existing is None:
            audit(
                conn, action="adjustment", result="created", event_id=event_id,
                rule_version=registry.version,
                decision=json.dumps({
                    "entry_id": entry_id, "entry_type": entry_type,
                    "posting_key": posting_key,
                    "adjustment_of": adjustment_of,
                }, ensure_ascii=False),
            )
        if manage_transaction:
            conn.execute("COMMIT")
        return entry_id
    except Exception:
        if manage_transaction:
            conn.execute("ROLLBACK")
        raise


def append_reclass_adjustment(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    event_id: str,
    new_category_id: str,
    source_issue_id: str,
    source_issue_version: int,
    manage_transaction: bool = True,
) -> str:
    """已 posted 重分类：金额 0、下一版本、事项保持 posted。

    (event_id, source_issue_id, source_issue_version) 是稳定重放身份；
    同一问题版本重放复用原调整，问题重开后的新版本必须追加下一版，
    不得误复用旧回答或把最新分类倒退。
    """
    if manage_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        replay_audit = conn.execute(
            "SELECT decision FROM audit_record WHERE event_id=?"
            " AND action='reclass_adjustment' AND result='created'"
            " AND json_extract(decision,'$.source_issue_id')=?"
            " AND json_extract(decision,'$.source_issue_version')=?"
            " ORDER BY timestamp LIMIT 1",
            (event_id, source_issue_id, source_issue_version),
        ).fetchone()
        if replay_audit is not None:
            decision = json.loads(replay_audit["decision"])
            try:
                audit_entry_id = decision["entry_id"]
                audit_category = decision["new_category_id"]
                audit_version = decision["adjustment_version"]
            except (KeyError, TypeError) as exc:
                raise PostingConflictError("重分类审计缺少稳定重放意图") from exc
            if new_category_id != audit_category:
                raise PostingConflictError(
                    "同一问题版本的重分类分类与审计意图不一致")
            if (not isinstance(audit_version, int)
                    or isinstance(audit_version, bool) or audit_version < 1):
                raise PostingConflictError("重分类审计版本无效")

            event = conn.execute(
                "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
            ).fetchone()
            original = _original_v0(conn, event_id)
            if event is None or original is None:
                raise PostingConflictError("重分类重放缺少事项或合法 expense／annual v0")
            if event["status"] != EventStatus.POSTED.value:
                raise PostingConflictError("重分类重放事项不在 posted 稳态")
            stable_conflicts = {
                field: {"expected": original[field], "actual": event[field]}
                for field in (
                    "currency", "origin_period", "amount_status",
                    "recognition_basis",
                )
                if event[field] != original[field]
            }
            if stable_conflicts:
                raise PostingConflictError(
                    "重分类重放的稳定事项事实与原分录不一致: "
                    + json.dumps(stable_conflicts, ensure_ascii=False,
                                 sort_keys=True)
                )

            # 预期只来自审计、合法原 v0 和稳定事项事实；当前 reclass
            # entry 是被核验对象，不得反向提供分类、周期、版本或认定依据。
            posting_key = (
                f"{event_id}:reclass_adjustment:"
                f"{original['accounting_period']}:{audit_version}"
            )
            expected = {
                "event_id": event_id,
                "entry_type": "reclass_adjustment",
                "amount_minor": 0,
                "currency": original["currency"],
                "accounting_period": original["accounting_period"],
                "origin_period": original["origin_period"],
                "amount_status": original["amount_status"],
                "category_id": audit_category,
                "recognition_basis": original["recognition_basis"],
                "adjustment_version": audit_version,
                "adjustment_of": original["entry_id"],
                "posting_key": posting_key,
            }
            entry = conn.execute(
                "SELECT * FROM ledger_entry WHERE entry_id=?", (audit_entry_id,)
            ).fetchone()
            if entry is None:
                raise PostingConflictError("重分类审计指向的原调整分录缺失")
            conflicts = {
                key: {"expected": value, "actual": entry[key]}
                for key, value in expected.items()
                if entry[key] != value
            }
            if conflicts:
                raise PostingConflictError(
                    "重分类分录与审计稳定意图冲突: "
                    + json.dumps(conflicts, ensure_ascii=False, sort_keys=True)
                )
            if not registry.category_exists(audit_category):
                raise PostingConflictError("重分类审计类目已不在注册表")
            # 完整意图已逐项核验，直接复用；不再经 write_entry 写重放审计。
            if manage_transaction:
                conn.execute("COMMIT")
            return audit_entry_id

        event = conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
        ).fetchone()
        if event is None or event["status"] != EventStatus.POSTED.value:
            raise ValueError(f"仅已 posted 事项可追加重分类: {event_id}")
        if not registry.category_exists(new_category_id):
            raise ValueError(f"非法重分类类目: {new_category_id}")
        original = _original_v0(conn, event_id)
        if original is None:
            raise ValueError(f"合法 expense／annual v0 不存在或不唯一: {event_id}")
        version = _next_version(conn, event_id)
        entry_id = append_adjustment(
            conn, registry, event_id=event_id,
            entry_type="reclass_adjustment", amount_minor=0,
            accounting_period=original["accounting_period"],
            origin_period=original["origin_period"], adjustment_version=version,
            adjustment_of=original["entry_id"], category_id=new_category_id,
            recognition_basis=event["recognition_basis"],
            amount_status=event["amount_status"], currency=event["currency"],
            manage_transaction=False,
        )
        old_category = event["category_id"]
        conn.execute(
            "UPDATE economic_event SET category_id=?,classification_status=?,"
            " status=? WHERE event_id=?",
            (new_category_id, ClassificationStatus.CONFIRMED.value,
             EventStatus.POSTED.value, event_id),
        )
        audit(
            conn, action="reclass_adjustment", result="created",
            event_id=event_id, issue_id=source_issue_id,
            rule_version=registry.version,
            decision=json.dumps({
                "entry_id": entry_id, "old_category_id": old_category,
                "new_category_id": new_category_id,
                "source_issue_id": source_issue_id,
                "source_issue_version": source_issue_version,
                "adjustment_version": version,
            }, ensure_ascii=False),
        )
        if manage_transaction:
            conn.execute("COMMIT")
        return entry_id
    except Exception:
        if manage_transaction:
            conn.execute("ROLLBACK")
        raise
