"""分类与入账门槛评估（M1）。

批次期分类与事实回答后的重算共用同一个统一重评函数
interaction.re_evaluate_event（M1-007）：金额、消费属性、重复状态、
分类全部检查；事实未决逐一登记问题（去重），不遗漏复合未决。
"""
from __future__ import annotations

import sqlite3

from bookkeeper.domain.enums import EventStatus
from bookkeeper.services.interaction import re_evaluate_event
from bookkeeper.services.rules import Registry
from bookkeeper.state.machines import transition


def classify_events(conn: sqlite3.Connection, registry: Registry, *,
                    event_ids: list[str] | None = None) -> dict:
    """对 candidate/evaluating 状态事项执行统一重评。"""
    query = ("SELECT * FROM economic_event WHERE status IN (?, ?)"
             " AND event_type='consumption'")
    params: list[str] = [EventStatus.CANDIDATE.value,
                         EventStatus.EVALUATING.value]
    if event_ids is not None:
        if not event_ids:
            return {"classified": [], "blocked": [], "excluded": []}
        query += " AND event_id IN (" + ",".join("?" for _ in event_ids) + ")"
        params.extend(event_ids)
    rows = conn.execute(query, params).fetchall()
    result = {"classified": [], "blocked": [], "excluded": []}
    for event in rows:
        if event["status"] != EventStatus.EVALUATING.value:
            transition("economic_event", event["status"],
                       EventStatus.EVALUATING.value)
            conn.execute(
                "UPDATE economic_event SET status=? WHERE event_id=?",
                (EventStatus.EVALUATING.value, event["event_id"]),
            )
        outcome = re_evaluate_event(conn, registry, event["event_id"])
        if outcome == "ready":
            result["classified"].append(event["event_id"])
        elif outcome == "excluded":
            result["excluded"].append(event["event_id"])
        else:
            result["blocked"].append(event["event_id"])
    return result
