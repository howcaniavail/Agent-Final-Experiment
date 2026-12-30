"""集中互动与配置化兜底（M4-A：四分区互动包＋可靠投递＋兜底通知）。

口径（工作流 v2.0 §9；M4 实施设计 0.10 §5—§8）：
- 互动包四分区纯派生；build 不写状态不计数，deliver 单事务投递；
- 投递幂等键 (batch_id, issue_id, issue_version)；通知幂等键
  (batch_id, issue_id, fallback_version)；
- 兜底到期集合在投递开始前确定并随投递事务持久化
  （checkpoint.fallback_due_issue_ids），崩溃恢复只读不倒推；
- 预算耗尽的 open 问题（重开后）不产生第四次常规提问：经不计数的
  最终处置投递完成 open→pending，随后进入兜底，不永久等待；
- answered ≠ resolved：回答按问题类型分派 Schema，校验与下游重算
  全部成功才 resolved；兜底写入（状态+分录+类目+问题）在同一事务，
  成功才能 deferred。
"""
from __future__ import annotations

from contextvars import ContextVar
import hashlib
import json
import sqlite3

from bookkeeper.domain.enums import (
    ClassificationStatus,
    EventStatus,
    IssueStatus,
)
from bookkeeper.domain.timeutil import iso, now, parse
from bookkeeper.services.helpers import audit, new_id, record_exception
from bookkeeper.services.rules import (
    Registry, effective_registry, match_rule, registry_for_batch)
from bookkeeper.state.machines import transition

MAX_ASK_ATTEMPTS = 3  # 初次＋2 次重提（attempt_policies.yaml user_question）
MAX_NO_PROGRESS = 3   # 无进展上限（v1.1.0 先到先触发，M4-B 接入兜底）
_FALLBACK_REASON_OVERRIDE = ContextVar(
    "bookkeeper_fallback_reason_override", default=None)

# 互动包固定四分区（工作流 v2.0 §9.1；不新增第五分区）
SECTION_NEW = "new_this_batch"
SECTION_LAST_MONTH = "last_month_leftover"
SECTION_EARLIER = "earlier_leftover"
SECTION_NOTIFICATIONS = "fallback_notifications"
SECTIONS = (SECTION_NEW, SECTION_LAST_MONTH, SECTION_EARLIER,
            SECTION_NOTIFICATIONS)

NON_EXPENSE_KINDS = {
    "investment_transfer", "transfer", "credit_card_or_loan_repayment",
    "top_up_withdrawal", "paid_by_other", "refund",
}

# 场景先例上下文字段（M3-C）：只收录已知（非 unknown）字段；
# 确定性逐字段相等匹配，未知字段不视为通配符
SCENARIO_CONTEXT_FIELDS = ("platform", "merchant", "consumption_kind",
                           "product")


def _event_precedent_context(conn: sqlite3.Connection,
                             event: sqlite3.Row) -> dict:
    """从事项关联观察提取场景先例上下文（仅已知字段）。"""
    obs = conn.execute(
        "SELECT o.platform, o.normalized_fields FROM observation o"
        " JOIN event_observation eo ON o.observation_id=eo.observation_id"
        " WHERE eo.event_id=? ORDER BY o.identity_key",
        (event["event_id"],)).fetchall()
    normalized: dict = {}
    platform = None
    for o in obs:
        if platform is None and o["platform"]:
            platform = o["platform"]
        normalized.update(json.loads(o["normalized_fields"]))
    candidates = {
        "platform": platform,
        "merchant": normalized.get("merchant"),
        "consumption_kind": event["consumption_kind"],
        "product": normalized.get("product"),
    }
    return {k: v for k, v in candidates.items()
            if v not in (None, "", "unknown")
            and k in SCENARIO_CONTEXT_FIELDS}


def _context_fingerprint(context: dict) -> str:
    """规范化上下文索引（非业务语义）：固定字段集＋排序键。"""
    import hashlib
    canonical = {k: str(context[k]).strip()
                 for k in SCENARIO_CONTEXT_FIELDS if k in context}
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _is_imported_precedent(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    return conn.execute(
        "SELECT 1 FROM issue WHERE issue_id=?"
        " AND issue_type='import_precedent_review'",
        (row["source_issue_id"],)).fetchone() is not None


def _scenario_matches(row: sqlite3.Row, context: dict, today: str, *,
                      business_date: str | None = None,
                      imported: bool = False) -> bool:
    """确定性逐字段相等；导入先例按业务日期闭区间，旧先例保持原窗口。"""
    if imported:
        if not business_date or row["effective_start"] > business_date \
                or (row["effective_end"] and row["effective_end"] < business_date):
            return False
    elif row["effective_end"] and row["effective_end"] <= today:
        return False
    ctx = json.loads(row["context_json"])
    if not ctx:
        return False
    for key, value in ctx.items():
        if context.get(key) in (None, "", "unknown"):
            return False
        if context[key] != value:
            return False
    return True


def _adopt_precedent(conn: sqlite3.Connection, registry: Registry,
                     event_id: str, target: str,
                     precedents: list[sqlite3.Row]) -> bool:
    """采用先例目标类目；目标类目无效时拒绝使用（PREC-009）。"""
    if not registry.category_exists(target):
        audit(conn, action="precedent", result="invalid_category_rejected",
              event_id=event_id,
              decision=json.dumps(
                  {"target": target,
                   "precedent_ids": [p["precedent_id"] for p in precedents]},
                  ensure_ascii=False))
        return False
    conn.execute(
        "UPDATE economic_event SET category_id=?, classification_status=?"
        " WHERE event_id=?",
        (target, ClassificationStatus.CONFIRMED.value, event_id),
    )
    for p in precedents:
        conn.execute(
            "UPDATE classification_precedent SET hit_count=hit_count+1,"
            " updated_at=? WHERE precedent_id=?",
            (iso(now()), p["precedent_id"]),
        )
    audit(conn, action="classify", result=target, event_id=event_id,
          rule_version=registry.version,
          decision=json.dumps(
              {"precedent_ids": [p["precedent_id"] for p in precedents],
               "scope": precedents[0]["scope"]}, ensure_ascii=False))
    return True


def _try_precedents(conn: sqlite3.Connection, registry: Registry,
                    event: sqlite3.Row) -> str:
    """有效先例匹配（M3-C）。返回 classified / conflict / none。

    单笔恒优先于场景；多条同目标场景先例可安全采用并全部记录；
    多目标（含多条有效单笔脏数据）→ precedent_conflict，不任选。
    """
    event_id = event["event_id"]
    profile = registry.profile.value
    today = iso(now())[:10]
    singles = conn.execute(
        "SELECT * FROM classification_precedent WHERE profile=?"
        " AND scope='single_event' AND event_id=? AND status='active'",
        (profile, event_id)).fetchall()
    business_date = event["business_time"][:10] if event["business_time"] else None
    valid_singles = []
    for row in singles:
        if _is_imported_precedent(conn, row):
            if business_date and row["effective_start"] <= business_date \
                    and (row["effective_end"] is None
                         or business_date <= row["effective_end"]):
                valid_singles.append(row)
        elif row["effective_end"] is None or row["effective_end"] > today:
            valid_singles.append(row)
    singles = valid_singles
    if len(singles) > 1:
        # 历史脏数据：多条有效单笔先例不任选（0.10）
        _ensure_issue(conn, "precedent_conflict", event_id,
                      event["origin_period"])
        _move_event(conn, event, EventStatus.BLOCKED.value)
        audit(conn, action="re_evaluate", result="precedent_conflict",
              event_id=event_id,
              decision=json.dumps(
                  {"precedent_ids": [p["precedent_id"] for p in singles]},
                  ensure_ascii=False))
        return "conflict"
    if singles:
        return ("classified"
                if _adopt_precedent(conn, registry, event_id,
                                    singles[0]["target_category_id"],
                                    list(singles))
                else "none")

    context = _event_precedent_context(conn, event)
    rows = conn.execute(
        "SELECT * FROM classification_precedent WHERE profile=?"
        " AND scope='scenario' AND status='active'",
        (profile,)).fetchall()
    matches = [
        row for row in rows
        if _scenario_matches(
            row, context, today, business_date=business_date,
            imported=_is_imported_precedent(conn, row))
    ]
    if not matches:
        return "none"
    targets = {m["target_category_id"] for m in matches}
    if len(targets) > 1:
        _ensure_issue(conn, "precedent_conflict", event_id,
                      event["origin_period"])
        _move_event(conn, event, EventStatus.BLOCKED.value)
        audit(conn, action="re_evaluate", result="precedent_conflict",
              event_id=event_id,
              decision=json.dumps(
                  {"precedent_ids": [p["precedent_id"] for p in matches],
                   "targets": sorted(targets)}, ensure_ascii=False))
        return "conflict"
    return ("classified"
            if _adopt_precedent(conn, registry, event_id,
                                next(iter(targets)), matches)
            else "none")


def _next_precedent_version(conn: sqlite3.Connection, *, profile: str,
                            scope: str, event_id: str | None,
                            fingerprint: str | None) -> int:
    """普通回答与导入审核共用的确定性版本分配。"""
    if scope == "single_event":
        row = conn.execute(
            "SELECT MAX(version) v FROM classification_precedent"
            " WHERE profile=? AND scope='single_event' AND event_id=?",
            (profile, event_id)).fetchone()
    else:
        row = conn.execute(
            "SELECT MAX(version) v FROM classification_precedent"
            " WHERE profile=? AND scope='scenario' AND context_fingerprint=?",
            (profile, fingerprint)).fetchone()
    return (row["v"] or 0) + 1


def _insert_precedent(conn: sqlite3.Connection, registry: Registry, *,
                      scope: str, event_id: str | None, context: dict,
                      target: str, source_issue_id: str,
                      source_answer_version: int, confirmed_at: str,
                      effective_start: str, effective_end: str | None,
                      audit_event_id: str | None) -> str:
    """在调用方事务内插入先例；不退役任何既有行。"""
    fingerprint = _context_fingerprint(context) if scope == "scenario" else None
    context_json = (json.dumps(context, ensure_ascii=False, sort_keys=True)
                    if scope == "scenario" else None)
    version = _next_precedent_version(
        conn, profile=registry.profile.value, scope=scope, event_id=event_id,
        fingerprint=fingerprint)
    precedent_id = new_id("pre")
    timestamp = iso(now())
    conn.execute(
        "INSERT INTO classification_precedent (precedent_id, profile,"
        " scope, event_id, context_json, context_fingerprint,"
        " target_category_id, source_issue_id, source_answer_version,"
        " confirmed_at, effective_start, effective_end, version, status,"
        " hit_count, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'active',0,?,?)",
        (precedent_id, registry.profile.value, scope, event_id,
         context_json, fingerprint, target, source_issue_id,
         source_answer_version, confirmed_at, effective_start, effective_end,
         version, timestamp, timestamp))
    audit(conn, action="precedent", result=f"saved:{scope}",
          event_id=audit_event_id, rule_version=registry.version,
          decision=json.dumps(
              {"precedent_id": precedent_id, "scope": scope,
               "context": context, "target": target,
               "source_issue_id": source_issue_id,
               "source_answer_version": source_answer_version},
              ensure_ascii=False))
    return precedent_id


def _save_precedent(conn: sqlite3.Connection, registry: Registry, *,
                    event: sqlite3.Row, target: str, scope: str,
                    source_issue_id: str,
                    source_answer_version: int) -> tuple[str | None, str]:
    """保存分类先例（M3-C）。返回 (precedent_id, 实际 scope)。

    只确认本笔 → single_event；用户明确场景可复用 → scenario。
    目标类目无效拒绝保存；scenario 上下文为空时回退 single_event。
    同事项既有有效单笔先例显式退役（新回答取代，行与版本保留）。
    """
    if not registry.category_exists(target):
        audit(conn, action="precedent", result="save_rejected_bad_category",
              event_id=event["event_id"],
              decision=json.dumps({"target": target}, ensure_ascii=False))
        return None, scope
    profile = registry.profile.value
    today = iso(now())[:10]
    actual_scope = scope
    context_json = None
    fingerprint = None
    context: dict = {}
    if scope == "scenario":
        context = _event_precedent_context(conn, event)
        if not context:
            actual_scope = "single_event"  # 上下文全未知，无法形成场景
        else:
            context_json = json.dumps(context, ensure_ascii=False,
                                      sort_keys=True)
            fingerprint = _context_fingerprint(context)

    if actual_scope == "single_event":
        old = conn.execute(
            "SELECT * FROM classification_precedent WHERE profile=?"
            " AND scope='single_event' AND event_id=? AND status='active'",
            (profile, event["event_id"])).fetchall()
        for o in old:
            conn.execute(
                "UPDATE classification_precedent SET status='retired',"
                " effective_end=?, updated_at=? WHERE precedent_id=?",
                (today, iso(now()), o["precedent_id"]),
            )
            audit(conn, action="precedent", result="retired_superseded",
                  event_id=event["event_id"],
                  decision=json.dumps(
                      {"precedent_id": o["precedent_id"],
                       "version": o["version"]}, ensure_ascii=False))
    precedent_id = _insert_precedent(
        conn, registry, scope=actual_scope,
        event_id=event["event_id"] if actual_scope == "single_event" else None,
        context=context, target=target, source_issue_id=source_issue_id,
        source_answer_version=source_answer_version, confirmed_at=today,
        effective_start=today, effective_end=None,
        audit_event_id=event["event_id"])
    return precedent_id, actual_scope


def _prev_month(period: str) -> str:
    """YYYY-MM 的上一月（确定性，不涉墙上时间）。"""
    year, month = int(period[:4]), int(period[5:7])
    return f"{year - 1:04d}-12" if month == 1 else f"{year:04d}-{month - 1:02d}"


def _batch_time_context(conn: sqlite3.Connection,
                        batch_key: str) -> tuple[str, str | None]:
    """批次时间基准（target_period, as_of_at）。

    只读 checkpoint 中创建时持久化的值，重放不用墙上时间重算。
    旧批次缺 target_period 时按创建审计月份推导；as_of_at 不可恢复
    时返回 None（显式未知，不以当前时间伪装创建时间）。
    """
    row = conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()
    if row is None:
        raise ValueError(f"批次不存在: {batch_key}")
    checkpoint = json.loads(row["checkpoint"] or "{}")
    target_period = checkpoint.get("target_period")
    as_of_at = checkpoint.get("as_of_at")
    created = None
    if not target_period or not as_of_at:
        created = conn.execute(
            "SELECT timestamp FROM audit_record WHERE batch_id=?"
            " AND action='batch' AND result='created'"
            " ORDER BY timestamp LIMIT 1",
            (batch_key,),
        ).fetchone()
    if not target_period:
        if created is None:
            raise ValueError(f"批次缺少创建时间基准: {batch_key}")
        target_period = created["timestamp"][:7]
    if not as_of_at and created is not None:
        # 旧批次可恢复时保留创建审计的完整时间戳；均不可恢复才为 None。
        as_of_at = created["timestamp"]
    return target_period, as_of_at


def _is_due(issue: sqlite3.Row) -> bool:
    """预算已耗尽（次数或无进展），进入到期集合而非常规提问区。"""
    return (issue["attempt_count"] >= MAX_ASK_ATTEMPTS
            or issue["no_progress_count"] >= MAX_NO_PROGRESS)


def compute_fallback_due(conn: sqlite3.Connection) -> list[str]:
    """兜底到期集合：open/pending 中已耗尽预算的问题（确定性排序）。"""
    rows = conn.execute(
        "SELECT issue_id FROM issue WHERE status IN (?, ?)"
        " AND issue_type NOT IN ('refund_unlinked','refund_excess')"
        " AND (attempt_count>=? OR no_progress_count>=?) ORDER BY issue_id",
        (IssueStatus.OPEN.value, IssueStatus.PENDING.value,
         MAX_ASK_ATTEMPTS, MAX_NO_PROGRESS),
    ).fetchall()
    return [r["issue_id"] for r in rows]


def _grace_fields(issue: sqlite3.Row, as_of_at: str | None) -> dict:
    """宽限展示（pack_grace_status 派生枚举，不落库）。"""
    deadline = issue["deadline"]
    if not deadline:
        return {"deadline": None, "remaining_grace": None,
                "grace_status": "not_in_monthly_close"}
    if as_of_at is None:
        return {"deadline": deadline, "remaining_grace": None,
                "grace_status": "unknown"}
    days = (parse(deadline) - parse(as_of_at)).days
    return {"deadline": deadline,
            "remaining_grace": days,
            "grace_status": "expired" if days < 0 else "in_grace"}


def _missing_info(issue: sqlite3.Row) -> str:
    """按问题类型说明缺少的信息或证据。"""
    issue_type = issue["issue_type"]
    if issue_type in ("classification", "precedent_conflict"):
        return "目标类目"
    if issue_type == "consumption_kind_unknown":
        return "消费属性"
    if issue_type == "amount_unknown":
        return "实际支付金额"
    if issue_type == "duplicate_unresolved":
        return "重复关系确认"
    if issue_type == "link_ambiguous":
        return "关联关系确认"
    if issue_type == "evidence_supplement":
        if issue["resolution"]:
            needed = json.loads(issue["resolution"]).get("needed_fields")
            if needed:
                return f"补证字段: {', '.join(needed)}"
        return "指定区间或指定交易的证据"
    if issue_type == "parse_diff_posted_event":
        return "采用或拒绝新解析结果的确认"
    if issue_type == "manual_query_required":
        return "人工执行指定区间查询"
    if issue_type == "refund_unlinked":
        return "退款与原消费的确定关联"
    if issue_type == "refund_excess":
        return "超出原实付部分的处置"
    return "待明确（未登记问题类型）"


def _fallback_consequence(issue: sqlite3.Row, registry: Registry) -> str:
    """每次投递都展示的最终兜底后果（人读）。"""
    issue_type = issue["issue_type"]
    if issue_type in ("classification", "precedent_conflict"):
        target = registry.fallback_targets.get("classification_fallback", "?")
        return (f"达到上限后归入兜底类目 {target} 并暂记入账"
                f"（保留 provisional，可凭新证据重新分类）")
    if issue_type in ("consumption_kind_unknown", "amount_unknown"):
        return "达到上限后搁置为例外，不计入支出，等待年结清算"
    if issue_type == "duplicate_unresolved":
        return "达到上限后保留疑似关系，不确定部分不计入支出"
    if issue_type == "link_ambiguous":
        return "达到上限后按关联关系不确定搁置，不按未关联消费入账"
    if issue_type == "evidence_supplement":
        if issue["scope"].startswith("event:"):
            return "达到上限后按底层事实复核：分类兜底或搁置例外"
        return ("达到上限后停止常规追问，缺口保持登记（仍存在），"
                "等待周期例外封存")
    if issue_type == "manual_query_required":
        return "达到上限后停止常规追问，缺口保持登记（仍存在）"
    if issue_type == "parse_diff_posted_event":
        return "达到上限后保留原账与新解析快照，等待新证据"
    if issue_type == "refund_unlinked":
        return "保持未关联，不冲减任何分类；等待迟到原消费或新证据"
    if issue_type == "refund_excess":
        return "仅保留有效分配，超额部分不自动记收入或负支出"
    return "未登记问题类型：产生规格错误，不自动兜底"


def _pack_item(conn: sqlite3.Connection, issue: sqlite3.Row, *,
               section: str, registry: Registry,
               as_of_at: str | None) -> dict:
    item = {
        "issue_id": issue["issue_id"],
        "issue_type": issue["issue_type"],
        "scope": issue["scope"],
        "origin_period": issue["origin_period"],
        "version": issue["version"],
        "status": issue["status"],
    }
    if section == SECTION_NOTIFICATIONS:
        record = json.loads(issue["fallback_record"] or "{}")
        item.update({
            "notification_only": True,
            "fallback_action": record.get("action"),
            "fallback_version": record.get("fallback_version", 1),
            "fallback_detail": record.get("detail"),
            "category_id": record.get("category_id"),
        })
        if record.get("action") == "stop_routine_ask_keep_gap_open":
            item["note"] = "缺口仍存在（保持 open），已停止常规追问"
        return item
    item.update({
        "attempt_count": issue["attempt_count"],
        "remaining_attempts": max(0, MAX_ASK_ATTEMPTS
                                  - issue["attempt_count"]),
        "no_progress_count": issue["no_progress_count"],
        "remaining_no_progress": max(0, MAX_NO_PROGRESS
                                     - issue["no_progress_count"]),
        "missing": _missing_info(issue),
        "fallback_consequence": _fallback_consequence(issue, registry),
        "final_ask": issue["attempt_count"] == MAX_ASK_ATTEMPTS - 1,
        **_grace_fields(issue, as_of_at),
    })
    return item


def _pack_hash(sections: dict) -> str:
    canonical = {
        section: [[item["issue_id"], item["version"]]
                  for item in sorted(sections[section],
                                     key=lambda i: i["issue_id"])]
        for section in SECTIONS
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def build_interaction_pack(conn: sqlite3.Connection, *,
                           batch_key: str, registry: Registry) -> dict:
    """构建四分区互动包（纯派生）：不写业务状态、不增计数、可重复预览。

    分区归属（全局 issue_id 去重，同一问题只进一个分区）：
    1. open，或当前版本首次投递发生在本批 → 本周新增；
    2. pending 且 origin_period=上月 → 上月月结遗留；
    3. 其他 pending → 更早周期遗留（含本月更早周次）；
    4. deferred 且未通知（或属本批通知） → 已兜底事项通知。
    预算耗尽的 open/pending 问题不进常规提问区（到期集合处理）。
    """
    target_period, as_of_at = _batch_time_context(conn, batch_key)
    rows = conn.execute(
        "SELECT * FROM issue WHERE status IN (?, ?, ?) ORDER BY issue_id",
        (IssueStatus.OPEN.value, IssueStatus.PENDING.value,
         IssueStatus.DEFERRED.value),
    ).fetchall()
    sections: dict[str, list] = {s: [] for s in SECTIONS}
    for issue in rows:
        status = issue["status"]
        if status in (IssueStatus.OPEN.value, IssueStatus.PENDING.value):
            if _is_due(issue):
                continue  # 到期集合：不第四次常规提问，不滞留常规区
            if status == IssueStatus.OPEN.value:
                section = SECTION_NEW
            else:
                first = conn.execute(
                    "SELECT batch_id FROM audit_record"
                    " WHERE action='deliver_issue' AND issue_id=?"
                    " AND json_extract(decision,'$.issue_version')=?"
                    " ORDER BY timestamp LIMIT 1",
                    (issue["issue_id"], issue["version"]),
                ).fetchone()
                if first is not None and first["batch_id"] == batch_key:
                    section = SECTION_NEW  # 本批次首次投递
                elif issue["origin_period"] == _prev_month(target_period):
                    section = SECTION_LAST_MONTH
                else:
                    section = SECTION_EARLIER
        else:  # deferred → 通知区（未通知，或属本批通知的重放重建）
            record = json.loads(issue["fallback_record"] or "{}")
            if (record.get("notification_notified_at") is not None
                    and record.get("notification_batch_key") != batch_key):
                continue
            section = SECTION_NOTIFICATIONS
        sections[section].append(
            _pack_item(conn, issue, section=section, registry=registry,
                       as_of_at=as_of_at))
    return {
        "batch_key": batch_key,
        "target_period": target_period,
        "as_of_at": as_of_at,
        "pack_hash": _pack_hash(sections),
        "sections": sections,
    }


def _delivered_before(conn: sqlite3.Connection, batch_key: str,
                      issue_id: str, issue_version: int,
                      fallback_version: int | None = None) -> bool:
    """投递幂等守卫：(batch_id, issue_id, issue_version)；
    通知追加 fallback_version。"""
    sql = ("SELECT 1 FROM audit_record WHERE action='deliver_issue'"
           " AND batch_id=? AND issue_id=?"
           " AND json_extract(decision,'$.issue_version')=?")
    params: list = [batch_key, issue_id, issue_version]
    if fallback_version is not None:
        sql += " AND json_extract(decision,'$.fallback_version')=?"
        params.append(fallback_version)
    return conn.execute(sql, params).fetchone() is not None


def _recover_persisted_answered(conn: sqlite3.Connection,
                                batch_key: str) -> None:
    """异常/旧数据遗留的 answered 缺少原子校验上下文，保守重开新版本。"""
    rows = conn.execute(
        "SELECT * FROM issue WHERE status=? ORDER BY issue_id",
        (IssueStatus.ANSWERED.value,),
    ).fetchall()
    for issue in rows:
        transition("issue", IssueStatus.ANSWERED.value,
                   IssueStatus.OPEN.value)
        conn.execute(
            "UPDATE issue SET status=?, version=version+1 WHERE issue_id=?",
            (IssueStatus.OPEN.value, issue["issue_id"]),
        )
        audit(conn, action="recover_issue", result="answered_reopened",
              batch_id=batch_key, issue_id=issue["issue_id"],
              decision=json.dumps(
                  {"from_status": IssueStatus.ANSWERED.value,
                   "reason": "missing_validated_atomic_context",
                   "new_version": issue["version"] + 1}, ensure_ascii=False))


def deliver_interaction_pack(conn: sqlite3.Connection, *,
                             batch_key: str, registry: Registry) -> dict:
    """成功投递互动包（单事务）：计数＋状态迁移＋通知写入＋审计。

    - 投递开始前确定 fallback_due_issue_ids 并写入 checkpoint
      （崩溃恢复只读，不按当前计数倒推）；
    - 同批同版本重复投递/重放经审计守卫零计数；
    - 预算耗尽的 open 问题：不计数的最终处置投递（open→pending，
      attempt_count 不变），不产生第四次常规提问、不永久等待；
    - 任一失败整体回滚：要么全部投递成功，要么零计数。
    """
    delivered: list[str] = []
    notifications: list[str] = []
    final_disposition: list[str] = []
    skipped = 0
    conn.execute("BEGIN")
    try:
        _recover_persisted_answered(conn, batch_key)
        pack = build_interaction_pack(conn, batch_key=batch_key,
                                      registry=registry)
        checkpoint_row = conn.execute(
            "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
        ).fetchone()
        checkpoint = json.loads(checkpoint_row["checkpoint"] or "{}")
        if "fallback_due_issue_ids" in checkpoint:
            # 重放（包括已持久化空集合）只读原到期快照，不按当前计数倒推。
            due = checkpoint["fallback_due_issue_ids"]
        else:
            due = compute_fallback_due(conn)
            checkpoint["fallback_due_issue_ids"] = due
            conn.execute(
                "UPDATE batch SET checkpoint=? WHERE batch_key=?",
                (json.dumps(checkpoint, ensure_ascii=False), batch_key),
            )

        for section in SECTIONS:
            for item in pack["sections"][section]:
                issue_id = item["issue_id"]
                if section == SECTION_NOTIFICATIONS:
                    fv = item["fallback_version"]
                    if _delivered_before(conn, batch_key, issue_id,
                                         item["version"],
                                         fallback_version=fv):
                        skipped += 1
                        continue
                    row = conn.execute(
                        "SELECT fallback_record FROM issue WHERE issue_id=?",
                        (issue_id,)).fetchone()
                    record = json.loads(row["fallback_record"] or "{}")
                    record["notification_notified_at"] = iso(now())
                    record["notification_batch_key"] = batch_key
                    record["notification_pack_hash"] = pack["pack_hash"]
                    conn.execute(
                        "UPDATE issue SET fallback_record=? WHERE issue_id=?",
                        (json.dumps(record, ensure_ascii=False), issue_id),
                    )
                    audit(conn, action="deliver_issue", result="notification",
                          batch_id=batch_key, issue_id=issue_id,
                          decision=json.dumps(
                              {"issue_version": item["version"],
                               "fallback_version": fv,
                               "section": section,
                               "pack_hash": pack["pack_hash"]},
                              ensure_ascii=False))
                    notifications.append(issue_id)
                    continue
                if _delivered_before(conn, batch_key, issue_id,
                                     item["version"]):
                    skipped += 1
                    continue
                current = item["status"]
                new_attempt = item["attempt_count"] + 1
                final_ask = new_attempt >= MAX_ASK_ATTEMPTS
                transition("issue", current, IssueStatus.PENDING.value)
                conn.execute(
                    "UPDATE issue SET status=?,"
                    " attempt_count=attempt_count+1 WHERE issue_id=?",
                    (IssueStatus.PENDING.value, issue_id),
                )
                result = ("final_ask" if final_ask
                          else "first_ask" if new_attempt == 1 else "re_ask")
                audit(conn, action="deliver_issue", result=result,
                      batch_id=batch_key, issue_id=issue_id,
                      decision=json.dumps(
                          {"issue_version": item["version"],
                           "section": section,
                           "pack_hash": pack["pack_hash"],
                           "final_ask": final_ask},
                          ensure_ascii=False))
                delivered.append(issue_id)

        # 预算耗尽的 open 问题（如重开后）：不计数的最终处置投递
        for issue_id in due:
            row = conn.execute(
                "SELECT * FROM issue WHERE issue_id=?", (issue_id,)
            ).fetchone()
            if row["status"] != IssueStatus.OPEN.value:
                continue  # pending 的到期问题由兜底路径直接处理
            if _delivered_before(conn, batch_key, issue_id, row["version"]):
                continue
            transition("issue", IssueStatus.OPEN.value,
                       IssueStatus.PENDING.value)
            conn.execute(
                "UPDATE issue SET status=? WHERE issue_id=?",
                (IssueStatus.PENDING.value, issue_id),
            )
            audit(conn, action="deliver_issue", result="final_disposition",
                  batch_id=batch_key, issue_id=issue_id,
                  decision=json.dumps(
                      {"issue_version": row["version"],
                       "section": None,
                       "pack_hash": pack["pack_hash"],
                       "counted": False},
                      ensure_ascii=False))
            final_disposition.append(issue_id)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "pack_hash": pack["pack_hash"],
        "delivered": delivered,
        "notifications": notifications,
        "final_disposition": final_disposition,
        "skipped": skipped,
        "fallback_due": due,
    }


def _event_observation_normalized(conn: sqlite3.Connection,
                                  event_id: str) -> dict:
    obs = conn.execute(
        "SELECT o.normalized_fields FROM observation o"
        " JOIN event_observation eo ON o.observation_id=eo.observation_id"
        " WHERE eo.event_id=?",
        (event_id,),
    ).fetchall()
    normalized: dict = {}
    for o in obs:
        normalized.update(json.loads(o["normalized_fields"]))
    return normalized


def _ensure_issue(
    conn: sqlite3.Connection,
    issue_type: str,
    event_id: str,
    origin_period: str,
    new_evidence: list | None = None,
) -> str:
    """同事项同类型问题全状态去重；仅明确新证据可自动重开。

    活跃问题直接复用；deferred/resolved 默认保守抑制，有证据时经
    reopen_issue 保留版本与历史链；cancelled 不自动重开也不另建。
    """
    scope = f"event:{event_id}"
    existing = conn.execute(
        "SELECT * FROM issue WHERE issue_type=? AND scope=?"
        " ORDER BY rowid DESC LIMIT 1",
        (issue_type, scope),
    ).fetchone()
    if existing:
        if existing["status"] in (IssueStatus.OPEN.value,
                                  IssueStatus.PENDING.value,
                                  IssueStatus.ANSWERED.value):
            return existing["issue_id"]
        if (new_evidence and existing["status"] in (
                IssueStatus.DEFERRED.value, IssueStatus.RESOLVED.value)):
            refs = json.loads(existing["evidence_refs"] or "[]")
            for ref in new_evidence:
                if ref not in refs:
                    refs.append(ref)
            return reopen_issue(conn, existing["issue_id"],
                                reason="new_evidence", evidence_refs=refs)
        audit(conn, action="create_issue",
              result="suppressed_existing_terminal",
              issue_id=existing["issue_id"], event_id=event_id,
              decision=json.dumps(
                  {"scope": scope, "existing_status": existing["status"]},
                  ensure_ascii=False))
        return existing["issue_id"]
    issue_id = new_id("iss")
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record) VALUES (?,?,?,?,1,0,0,NULL,?,1,?,NULL,NULL)",
        (issue_id, issue_type, f"event:{event_id}",
         IssueStatus.OPEN.value, origin_period, "[]"),
    )
    audit(conn, action="create_issue", result=issue_type, issue_id=issue_id,
          event_id=event_id)
    return issue_id


def _move_event(
    conn: sqlite3.Connection,
    event: sqlite3.Row,
    target: str,
    context: dict | None = None,
) -> None:
    current = event["status"]
    if current == target:
        return
    transition("economic_event", current, target, context=context)
    conn.execute(
        "UPDATE economic_event SET status=? WHERE event_id=?",
        (target, event["event_id"]),
    )


def _cancel_issues_for_excluded_event(
    conn: sqlite3.Connection, event_id: str, kind: str
) -> list[str]:
    """事项明确排除后，取消其其他活跃问题（M1-008）。

    pending → cancelled 按状态机执行；open 问题先经合法投递迁移
    再取消；answered 问题不动，由回答流程完成 resolved。
    cancelled 不计入活跃问题。
    """
    rows = conn.execute(
        "SELECT issue_id, status FROM issue WHERE scope=?"
        " AND status IN (?, ?)",
        (f"event:{event_id}", IssueStatus.OPEN.value,
         IssueStatus.PENDING.value),
    ).fetchall()
    cancelled = []
    for issue in rows:
        if issue["status"] == IssueStatus.OPEN.value:
            transition("issue", IssueStatus.OPEN.value,
                       IssueStatus.PENDING.value)
            conn.execute(
                "UPDATE issue SET status=? WHERE issue_id=?",
                (IssueStatus.PENDING.value, issue["issue_id"]),
            )
        transition("issue", IssueStatus.PENDING.value,
                   IssueStatus.CANCELLED.value)
        conn.execute(
            "UPDATE issue SET status=?, resolution=? WHERE issue_id=?",
            (
                IssueStatus.CANCELLED.value,
                json.dumps({"cancel_reason": f"event_excluded:{kind}"},
                           ensure_ascii=False),
                issue["issue_id"],
            ),
        )
        audit(conn, action="cancel_issue",
              result=f"event_excluded:{kind}", issue_id=issue["issue_id"],
              event_id=event_id)
        cancelled.append(issue["issue_id"])
    return cancelled


def re_evaluate_event(
    conn: sqlite3.Connection, registry: Registry, event_id: str
) -> str:
    """统一事项重评（M1-007）。

    金额、消费属性、重复状态、分类全部重新检查，而不是只处理刚
    回答的字段：任何事实未决 → blocked 并确保对应问题存在（去重）；
    全部齐备且分类完成 → ready_to_post。返回最终处置。
    """
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
    ).fetchone()
    kind = event["consumption_kind"]

    # 兜底门禁（M3-001R）：关联冲突未决的事项不得进入 ready_to_post，
    # 即使金额、消费属性、分类等其他问题均已回答
    if event["match_status"] == "ambiguous_blocked":
        _ensure_issue(conn, "link_ambiguous", event_id,
                      event["origin_period"])
        _move_event(conn, event, EventStatus.BLOCKED.value)
        audit(conn, action="re_evaluate", result="link_ambiguous_blocked",
              event_id=event_id)
        return "blocked"

    if kind in NON_EXPENSE_KINDS:
        _move_event(conn, event, EventStatus.EXCLUDED.value)
        _cancel_issues_for_excluded_event(conn, event_id, kind)
        audit(conn, action="re_evaluate", result=f"excluded:{kind}",
              event_id=event_id)
        return "excluded"

    fact_missing = False
    if event["amount_minor"] is None or not event["paid_amount_confirmed"]:
        _ensure_issue(conn, "amount_unknown", event_id,
                      event["origin_period"])
        fact_missing = True
    if kind == "undetermined":
        _ensure_issue(conn, "consumption_kind_unknown", event_id,
                      event["origin_period"])
        fact_missing = True
    if fact_missing:
        _move_event(conn, event, EventStatus.BLOCKED.value)
        audit(conn, action="re_evaluate", result="fact_missing_blocked",
              event_id=event_id)
        return "blocked"

    # 事实齐备：重复状态做确定性确认（M3-B：仅当全部关联观察具备
    # 稳定平台 ID 时才自动确认；无稳定 ID 无法排除重复时保持未决，
    # 生成 duplicate_unresolved 问题，不写入 confirmed_not_duplicate）
    if event["duplicate_status"] == "unchecked":
        missing_id = conn.execute(
            "SELECT COUNT(*) c FROM observation o"
            " JOIN event_observation eo ON o.observation_id=eo.observation_id"
            " WHERE eo.event_id=? AND o.platform_record_id IS NULL",
            (event_id,),
        ).fetchone()["c"]
        if missing_id == 0:
            conn.execute(
                "UPDATE economic_event SET duplicate_status=?"
                " WHERE event_id=?",
                ("confirmed_not_duplicate", event_id),
            )
        else:
            conn.execute(
                "UPDATE economic_event SET duplicate_status=?"
                " WHERE event_id=?",
                ("suspected_duplicate_candidate", event_id),
            )
            _ensure_issue(conn, "duplicate_unresolved", event_id,
                          event["origin_period"])
            _move_event(conn, event, EventStatus.BLOCKED.value)
            audit(conn, action="re_evaluate",
                  result="duplicate_unresolved_blocked", event_id=event_id)
            return "blocked"
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
    ).fetchone()
    gate = bool(
        event["personal_consumption_confirmed"]
        and event["paid_amount_confirmed"]
        and event["duplicate_status"] == "confirmed_not_duplicate"
    )

    if not event["category_id"]:
        normalized = _event_observation_normalized(conn, event_id)
        rule = match_rule(
            registry, normalized, as_of_date=event["business_time"][:10])
        if rule and rule.get("target_category"):
            conn.execute(
                "UPDATE economic_event SET category_id=?,"
                " classification_status=? WHERE event_id=?",
                (rule["target_category"],
                 ClassificationStatus.CONFIRMED.value, event_id),
            )
            audit(conn, action="classify",
                  result=rule["target_category"], event_id=event_id,
                  rule_version=registry.version,
                  decision=json.dumps({"rule_id": rule["rule_id"]},
                                      ensure_ascii=False))
        else:
            # 决策顺序（M3-C）：注册表规则 → 有效先例（单笔＞场景）
            # → 集中问题。M3 不调用模型制造窄范围新判断。
            precedent_outcome = _try_precedents(conn, registry, event)
            if precedent_outcome == "conflict":
                return "blocked"
            if precedent_outcome == "none":
                _ensure_issue(conn, "classification", event_id,
                              event["origin_period"])
                _move_event(conn, event, EventStatus.BLOCKED.value)
                audit(conn, action="re_evaluate",
                      result="classification_issue", event_id=event_id)
                return "blocked"

    _move_event(conn, event, EventStatus.READY.value,
                context={"posting_gate": gate})
    audit(conn, action="re_evaluate", result="ready_to_post",
          event_id=event_id)
    return "ready"


def _issue_belongs_to_batch(conn: sqlite3.Connection, *, issue_id: str,
                            batch_key: str) -> bool:
    """只接受明确指向 issue+batch 的投递或反馈证据，不信任批次行本身。"""
    return conn.execute(
        "SELECT 1 FROM audit_record"
        " WHERE (issue_id=? OR json_extract(decision,'$.issue_id')=?)"
        " AND (batch_id=? OR json_extract(decision,'$.batch_key')=?"
        "      OR json_extract(decision,'$.batch_id')=?)"
        " AND (action IN"
        "      ('deliver_issue','answer_issue','no_progress_mark',"
        "       'feedback_batch_closed')"
        "      OR json_extract(decision,'$.feedback_batch_id') IS NOT NULL)"
        " LIMIT 1",
        (issue_id, issue_id, batch_key, batch_key, batch_key),
    ).fetchone() is not None


def _registry_for_issue(conn: sqlite3.Connection, registry: Registry, *,
                        issue_id: str, batch_key: str | None,
                        feedback_batch_id: str | None) -> Registry:
    """在回答写事务内确定原批次规则；多批归属必须显式消歧。"""
    if batch_key is not None:
        if not _issue_belongs_to_batch(
                conn, issue_id=issue_id, batch_key=batch_key):
            raise ValueError("issue_not_in_batch")
        return registry_for_batch(
            conn, registry, batch_key=batch_key, freeze=True)
    candidates = set()
    if feedback_batch_id is not None:
        rows = conn.execute(
            "SELECT DISTINCT batch_id FROM audit_record WHERE batch_id IS NOT NULL"
            " AND json_extract(decision,'$.feedback_batch_id')=?",
            (feedback_batch_id,)).fetchall()
        candidates.update(row["batch_id"] for row in rows)
    if not candidates:
        rows = conn.execute(
            "SELECT DISTINCT batch_id FROM audit_record"
            " WHERE action='deliver_issue' AND issue_id=? AND batch_id IS NOT NULL",
            (issue_id,)).fetchall()
        candidates.update(row["batch_id"] for row in rows)
    if len(candidates) > 1:
        raise ValueError("issue_batch_context_required")
    if candidates:
        return registry_for_batch(
            conn, registry, batch_key=next(iter(candidates)))
    return effective_registry(conn, registry)


def answer_issue(
    conn: sqlite3.Connection,
    registry: Registry,
    issue_id: str,
    *,
    category: str | None = None,
    consumption_kind: str | None = None,
    amount_minor: int | None = None,
    precedent_scope: str | None = None,
    feedback_batch_id: str | None = None,
    batch_key: str | None = None,
) -> str:
    """脚本化回答，按问题类型分派 Schema（M1-004）。

    全部参数为 None 表示用户未触及该问题（记无进展）。
    返回：no_progress / resolved / reopened。
    类型不匹配的回答拒绝（ValueError），不推进状态。
    precedent_scope（M3-C）：分类/先例冲突回答的适用范围，
    "single_event"（默认，只确认本笔）或 "scenario"（用户明确场景
    可复用）；绝不自动泛化为长期规则（不写注册表）。
    feedback_batch_id/batch_key（M4-B）：反馈包上下文，提供时在同一
    事务写入回答幂等审计（反馈幂等作用域 (batch_key, feedback_batch_id)）。
    """
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        # 规则解析与后续回答、重算、分类、入账和审计共用同一冻结副本。
        registry = _registry_for_issue(
            conn, registry, issue_id=issue_id, batch_key=batch_key,
            feedback_batch_id=feedback_batch_id)
        issue = conn.execute(
            "SELECT * FROM issue WHERE issue_id=?", (issue_id,)
        ).fetchone()
        if issue is None or issue["status"] != IssueStatus.PENDING.value:
            raise ValueError(f"问题不处于 pending: {issue_id}")
        issue_type = issue["issue_type"]

        if category is None and consumption_kind is None and amount_minor is None:
            transition("issue", IssueStatus.PENDING.value,
                       IssueStatus.PENDING.value)
            conn.execute(
                "UPDATE issue SET no_progress_count=no_progress_count+1"
                " WHERE issue_id=?", (issue_id,))
            audit(conn, action="answer_issue", result="no_progress",
                  issue_id=issue_id,
                  decision=None if feedback_batch_id is not None else json.dumps({
                      "ruleset_hash": registry._ruleset_manifest["ruleset_hash"],
                      "ruleset_version": registry.version}, ensure_ascii=False))
            if feedback_batch_id is not None:
                _feedback_answer_guard_audit(
                    conn, batch_key=batch_key, issue_id=issue_id,
                    feedback_batch_id=feedback_batch_id, result="no_progress")
            if owns_transaction:
                conn.execute("COMMIT")
            return "no_progress"

        # 类型校验全部在状态迁移前完成。
        scope = "single_event"
        if issue_type in ("classification", "precedent_conflict"):
            if category is None:
                raise ValueError(f"分类/先例冲突问题只接受类目回答: {issue_id}")
            scope = precedent_scope or "single_event"
            if scope not in ("single_event", "scenario"):
                raise ValueError(f"非法先例适用范围: {precedent_scope}")
        elif issue_type == "consumption_kind_unknown":
            if consumption_kind is None:
                raise ValueError(f"消费属性问题只接受消费属性回答: {issue_id}")
        elif issue_type in ("amount_unknown", "posting_gate_unmet"):
            if amount_minor is None:
                raise ValueError(f"金额未决问题只接受金额回答: {issue_id}")
        else:
            raise ValueError(f"未知问题类型，拒绝回答: {issue_type}")

        if feedback_batch_id is None:
            audit(conn, action="answer_issue", result="ruleset_context",
                  issue_id=issue_id, decision=json.dumps({
                      "ruleset_hash": registry._ruleset_manifest["ruleset_hash"],
                      "ruleset_version": registry.version}, ensure_ascii=False))
        result = _apply_answer(
            conn, registry, issue, category=category,
            consumption_kind=consumption_kind, amount_minor=amount_minor,
            scope=scope)
        if feedback_batch_id is not None:
            _feedback_answer_guard_audit(
                conn, batch_key=batch_key, issue_id=issue_id,
                feedback_batch_id=feedback_batch_id, result=result)
        if owns_transaction:
            conn.execute("COMMIT")
        return result
    except BaseException:
        if owns_transaction and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _feedback_answer_guard_audit(conn: sqlite3.Connection, *,
                                 batch_key: str | None, issue_id: str,
                                 feedback_batch_id: str,
                                 result: str) -> None:
    """反馈回答幂等守卫审计（与回答落库同事务）。"""
    audit(conn, action="answer_issue", result=f"feedback:{result}",
          batch_id=batch_key, issue_id=issue_id,
          decision=json.dumps({"feedback_batch_id": feedback_batch_id},
                              ensure_ascii=False))


def _feedback_answered_before(conn: sqlite3.Connection, *,
                              batch_key: str, issue_id: str,
                              feedback_batch_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM audit_record WHERE action='answer_issue'"
        " AND batch_id=? AND issue_id=?"
        " AND json_extract(decision,'$.feedback_batch_id')=?",
        (batch_key, issue_id, feedback_batch_id),
    ).fetchone() is not None


def _feedback_no_progress_issue_ids(conn: sqlite3.Connection, *,
                                    batch_key: str,
                                    feedback_batch_id: str) -> list[str]:
    """本反馈导致无进展的问题集合（含失败后的重放恢复）。

    显式空回答与未触及标记都只从本反馈审计重建，绝不扫描无关批次；
    当前计数未达上限或已非 pending 的问题不在即时兜底集合中。
    """
    rows = conn.execute(
        "SELECT DISTINCT i.issue_id FROM issue i"
        " JOIN audit_record a ON a.issue_id=i.issue_id AND a.batch_id=?"
        " WHERE json_extract(a.decision,'$.feedback_batch_id')=?"
        " AND ((a.action='answer_issue' AND a.result='feedback:no_progress')"
        " OR (a.action='no_progress_mark' AND a.result='marked'))"
        " AND i.status=? AND i.no_progress_count>=? ORDER BY i.issue_id",
        (batch_key, feedback_batch_id, IssueStatus.PENDING.value,
         MAX_NO_PROGRESS),
    ).fetchall()
    return [r["issue_id"] for r in rows]


def submit_feedback(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    batch_key: str,
    feedback_batch_id: str,
    answers: list[dict],
) -> dict:
    """处理反馈包（M4-B：回答＋无进展＋兜底；M4-C 补充批次恢复）。

    - 反馈幂等作用域 (batch_key, feedback_batch_id)：整包重放零副作用；
    - 混合校验：回答的问题必须在本批投递过，跨批次反馈拒绝混合；
    - 未触及的本批已投递问题各记一次无进展（幂等）；
    - 无进展达上限的问题在反馈处理结束时立即兜底（次数触发的兜底
      留给下一计划批次的持久化到期集合）。
    """
    batch = conn.execute(
        "SELECT batch_key FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()
    if batch is None:
        raise ValueError(f"批次不存在: {batch_key}")
    registry = registry_for_batch(conn, registry, batch_key=batch_key)
    closed = conn.execute(
        "SELECT 1 FROM audit_record WHERE action='feedback_batch_closed'"
        " AND batch_id=? AND json_extract(decision,'$.feedback_batch_id')=?",
        (batch_key, feedback_batch_id),
    ).fetchone()
    if closed:
        # closed 只表示反馈内容已应用，不表示批次恢复已完成（M4-C）：
        # 不重复回答/计数/兜底；批次仍 awaiting 则续做一次幂等恢复
        replayed = {"replayed": True, "batch_key": batch_key,
                    "feedback_batch_id": feedback_batch_id}
        resume = _resume_batch_if_awaiting(conn, registry, batch_key)
        if resume is not None:
            replayed["resume"] = resume
        return replayed

    # 混合校验：回答的问题必须与本批相关（本批投递过）
    for answer in answers:
        related = conn.execute(
            "SELECT 1 FROM audit_record WHERE action='deliver_issue'"
            " AND batch_id=? AND issue_id=?",
            (batch_key, answer["issue_id"]),
        ).fetchone()
        if related is None:
            raise ValueError(
                f"问题不属于本反馈批次，请分批提交: {answer['issue_id']}"
            )

    answered: list[dict] = []
    for answer in answers:
        issue_id = answer["issue_id"]
        if _feedback_answered_before(conn, batch_key=batch_key,
                                     issue_id=issue_id,
                                     feedback_batch_id=feedback_batch_id):
            continue  # 同反馈包重放不重复回答
        result = answer_issue(
            conn, registry, issue_id,
            category=answer.get("category"),
            consumption_kind=answer.get("consumption_kind"),
            amount_minor=answer.get("amount_minor"),
            precedent_scope=answer.get("precedent_scope"),
            feedback_batch_id=feedback_batch_id, batch_key=batch_key)
        answered.append({"issue_id": issue_id, "result": result})

    # 未触及的本批已投递 pending 问题：各记一次无进展（幂等）
    touched = {a["issue_id"] for a in answers}
    delivered = conn.execute(
        "SELECT DISTINCT issue_id FROM audit_record"
        " WHERE action='deliver_issue' AND batch_id=?",
        (batch_key,),
    ).fetchall()
    no_progress_marked: list[str] = []
    for row in delivered:
        issue_id = row["issue_id"]
        if issue_id in touched:
            continue
        issue = conn.execute(
            "SELECT status FROM issue WHERE issue_id=?", (issue_id,)
        ).fetchone()
        if issue is None or issue["status"] != IssueStatus.PENDING.value:
            continue
        if conn.execute(
                "SELECT 1 FROM audit_record WHERE action='no_progress_mark'"
                " AND batch_id=? AND issue_id=?"
                " AND json_extract(decision,'$.feedback_batch_id')=?",
                (batch_key, issue_id, feedback_batch_id)).fetchone():
            continue
        transition("issue", IssueStatus.PENDING.value,
                   IssueStatus.PENDING.value)
        conn.execute("BEGIN")
        try:
            conn.execute(
                "UPDATE issue SET no_progress_count=no_progress_count+1"
                " WHERE issue_id=?", (issue_id,))
            audit(conn, action="no_progress_mark", result="marked",
                  batch_id=batch_key, issue_id=issue_id,
                  decision=json.dumps(
                      {"feedback_batch_id": feedback_batch_id},
                      ensure_ascii=False))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        no_progress_marked.append(issue_id)

    # 无进展达上限：只处理本反馈的因果集合；重放从审计恢复同一集合。
    due_no_progress = _feedback_no_progress_issue_ids(
        conn, batch_key=batch_key, feedback_batch_id=feedback_batch_id)
    from bookkeeper.services.posting import write_entry
    fallbacks = apply_fallbacks(conn, registry, write_entry,
                                due_issue_ids=due_no_progress)

    result = {
        "replayed": False,
        "batch_key": batch_key,
        "feedback_batch_id": feedback_batch_id,
        "answered": answered,
        "no_progress": no_progress_marked,
        "fallbacks": fallbacks,
    }
    if fallbacks["l4"] is not None:
        # 即时兜底失败也是原批次 L4：不得 closed，等待同反馈恢复重试。
        from bookkeeper.services.batch import _fail_batch_l4
        _fail_batch_l4(conn, batch_key, result, fallbacks["l4"])
        return result

    audit(conn, action="feedback_batch_closed", result="applied",
          batch_id=batch_key,
          decision=json.dumps(
              {"feedback_batch_id": feedback_batch_id,
               "answered": len(answered),
               "no_progress": len(no_progress_marked),
               "deferred": len(fallbacks["deferred"])},
              ensure_ascii=False))
    # 全部回答处理完后，原批次只恢复一次（M4-C）；终态批次不重开
    resume = _resume_batch_if_awaiting(conn, registry, batch_key)
    if resume is not None:
        result["resume"] = resume
    return result


def _resume_batch_if_awaiting(conn: sqlite3.Connection,
                              registry: Registry,
                              batch_key: str) -> dict | None:
    """恢复等待反馈或本反馈 L4 失败的原批次（不重新采集）。

    恢复管线各步骤幂等；failed 仅从持久化 resume_stage 承接，普通终态
    批次仍不重开。
    """
    row = conn.execute(
        "SELECT current_stage, checkpoint FROM batch WHERE batch_key=?",
        (batch_key,),
    ).fetchone()
    stage = row["current_stage"]
    checkpoint = json.loads(row["checkpoint"] or "{}")
    if stage != "awaiting_feedback" and not (
            stage == "failed" and checkpoint.get("resume_stage") == "posting"):
        return None
    from bookkeeper.services.batch import run_batch
    return run_batch(conn, batch_key, registry)


def _apply_answer(
    conn: sqlite3.Connection,
    registry: Registry,
    issue: sqlite3.Row,
    *,
    category: str | None,
    consumption_kind: str | None,
    amount_minor: int | None,
    scope: str,
) -> str:
    """回答落库与下游重算（调用方事务内；M3-003）。"""
    issue_id = issue["issue_id"]
    issue_type = issue["issue_type"]
    transition("issue", IssueStatus.PENDING.value,
               IssueStatus.ANSWERED.value)
    conn.execute(
        "UPDATE issue SET status=? WHERE issue_id=?",
        (IssueStatus.ANSWERED.value, issue_id),
    )
    event_id = issue["scope"].split(":", 1)[1]

    # ---- 校验与下游重算（全部成功才 resolved）----
    if issue_type in ("classification", "precedent_conflict"):
        # 分类必须存在于注册表（PERSONAL-021 不新增类目）
        if not registry.category_exists(category):
            transition("issue", IssueStatus.ANSWERED.value,
                       IssueStatus.OPEN.value)
            conn.execute(
                "UPDATE issue SET status=?, version=version+1"
                " WHERE issue_id=?",
                (IssueStatus.OPEN.value, issue_id),
            )
            audit(conn, action="answer_issue",
                  result="validation_failed_reopen", issue_id=issue_id,
                  decision=json.dumps({"answer": category},
                                      ensure_ascii=False))
            return "reopened"
        event = conn.execute(
            "SELECT * FROM economic_event WHERE event_id=?",
            (event_id,)).fetchone()
        precedent_id, actual_scope = _save_precedent(
            conn, registry, event=event, target=category, scope=scope,
            source_issue_id=issue_id,
            source_answer_version=issue["version"])
        resolution = {"category_id": category,
                      "precedent_id": precedent_id,
                      "precedent_scope": actual_scope}
        if issue_type == "precedent_conflict":
            # 冲突裁定留痕：保留双方命中依据；scenario 复用时显式退役
            # 被否决的冲突场景先例（行与版本保留，不静默覆盖）
            context = _event_precedent_context(conn, event)
            rows = conn.execute(
                "SELECT * FROM classification_precedent WHERE profile=?"
                " AND scope='scenario' AND status='active'",
                (registry.profile.value,)).fetchall()
            today = iso(now())[:10]
            business_date = (event["business_time"][:10]
                             if event["business_time"] else None)
            conflicting = [
                row for row in rows
                if _scenario_matches(
                    row, context, today, business_date=business_date,
                    imported=_is_imported_precedent(conn, row))
            ]
            retired = []
            if actual_scope == "scenario":
                for r in conflicting:
                    if r["target_category_id"] != category:
                        conn.execute(
                            "UPDATE classification_precedent"
                            " SET status='retired', effective_end=?,"
                            " updated_at=? WHERE precedent_id=?",
                            (today, iso(now()), r["precedent_id"]),
                        )
                        retired.append(r["precedent_id"])
            resolution["conflicting_precedent_ids"] = [
                r["precedent_id"] for r in conflicting]
            resolution["retired_precedent_ids"] = retired
            resolution["ruling"] = "user_ruled"
        if event["status"] == EventStatus.POSTED.value:
            # 原分录不可变：已入账分类回答追加 0 金额重分类，事项保持
            # posted；回答、先例、调整、审计由外层事务共同提交。
            from bookkeeper.services.adjustments import append_reclass_adjustment
            append_reclass_adjustment(
                conn, registry, event_id=event_id, new_category_id=category,
                source_issue_id=issue_id, source_issue_version=issue["version"],
                manage_transaction=False,
            )
        else:
            conn.execute(
                "UPDATE economic_event SET category_id=?,"
                " classification_status=?, status=? WHERE event_id=?",
                (category, ClassificationStatus.CONFIRMED.value,
                 EventStatus.READY.value, event_id),
            )
    elif issue_type == "consumption_kind_unknown":
        valid_kinds = NON_EXPENSE_KINDS | {"ordinary_consumption", "fee"}
        if consumption_kind not in valid_kinds:
            transition("issue", IssueStatus.ANSWERED.value,
                       IssueStatus.OPEN.value)
            conn.execute(
                "UPDATE issue SET status=?, version=version+1"
                " WHERE issue_id=?",
                (IssueStatus.OPEN.value, issue_id),
            )
            audit(conn, action="answer_issue",
                  result="validation_failed_reopen", issue_id=issue_id,
                  decision=json.dumps({"answer": consumption_kind},
                                      ensure_ascii=False))
            return "reopened"
        resolution = {"consumption_kind": consumption_kind}
        conn.execute(
            "UPDATE economic_event SET consumption_kind=? WHERE event_id=?",
            (consumption_kind, event_id),
        )
        re_evaluate_event(conn, registry, event_id)
    else:  # amount_unknown / posting_gate_unmet
        if amount_minor < 0:
            transition("issue", IssueStatus.ANSWERED.value,
                       IssueStatus.OPEN.value)
            conn.execute(
                "UPDATE issue SET status=?, version=version+1"
                " WHERE issue_id=?",
                (IssueStatus.OPEN.value, issue_id),
            )
            return "reopened"
        resolution = {"amount_minor": amount_minor,
                      "recognition_basis": "user_specified"}
        conn.execute(
            "UPDATE economic_event SET amount_minor=?,"
            " amount_status='confirmed',"
            " recognition_basis='user_specified',"
            " paid_amount_confirmed=1 WHERE event_id=?",
            (amount_minor, event_id),
        )
        re_evaluate_event(conn, registry, event_id)

    transition(
        "issue", IssueStatus.ANSWERED.value, IssueStatus.RESOLVED.value,
        context={"validated_and_recomputed": True},
    )
    conn.execute(
        "UPDATE issue SET status=?, resolution=? WHERE issue_id=?",
        (IssueStatus.RESOLVED.value,
         json.dumps(resolution, ensure_ascii=False), issue_id),
    )
    audit(conn, action="answer_issue", result="resolved",
          issue_id=issue_id, event_id=event_id,
          decision=json.dumps(resolution, ensure_ascii=False))
    return "resolved"


# ---------------- 兜底矩阵（M4-B，M4 实施设计 0.10 §9） ----------------

CLASSIFICATION_FALLBACK_TYPES = ("classification", "precedent_conflict")
FACT_FALLBACK_TYPES = ("consumption_kind_unknown", "amount_unknown",
                       "duplicate_unresolved", "link_ambiguous",
                       "transfer_nature")
SOURCE_FALLBACK_TYPES = ("manual_query_required",)

_FACT_ISSUE_TYPES = ("amount_unknown", "consumption_kind_unknown",
                     "duplicate_unresolved", "link_ambiguous")


def _fallback_reason(issue: sqlite3.Row) -> str:
    override = _FALLBACK_REASON_OVERRIDE.get()
    if override is not None:
        return override
    if (issue["no_progress_count"] >= MAX_NO_PROGRESS
            and issue["attempt_count"] < MAX_ASK_ATTEMPTS):
        return "no_progress_limit_reached"
    return "interaction_limit_reached"


def _new_fallback_record(issue: sqlite3.Row, *, action: str, reason: str,
                         extra: dict | None = None) -> str:
    """构造兜底记录：重开再兜底时旧记录压入 previous_fallbacks 历史链，
    fallback_version 递增，通知状态重置为未通知。"""
    old = json.loads(issue["fallback_record"] or "{}")
    previous = list(old.get("previous_fallbacks", []))
    if old:
        previous.append({
            k: v for k, v in old.items()
            if k not in ("notification_notified_at",
                         "notification_batch_key",
                         "notification_pack_hash",
                         "previous_fallbacks")
        })
    record = {
        "reason": reason,
        "action": action,
        "fallback_version": len(previous) + 1,
        "original_issue": issue["issue_id"],
        **(extra or {}),
        "notification_notified_at": None,
        "notification_batch_key": None,
        "notification_pack_hash": None,
        "previous_fallbacks": previous,
    }
    return json.dumps(record, ensure_ascii=False)


def _only_classification_missing(conn: sqlite3.Connection,
                                 event: sqlite3.Row) -> bool:
    """分类兜底前提复核：重新检查整个事项，确认仅剩分类未决。"""
    if event["status"] != EventStatus.BLOCKED.value:
        return False
    if event["amount_minor"] is None or not event["paid_amount_confirmed"]:
        return False
    kind = event["consumption_kind"]
    if kind in (None, "undetermined") or kind in NON_EXPENSE_KINDS:
        return False
    if event["duplicate_status"] != "confirmed_not_duplicate":
        return False
    if event["match_status"] == "ambiguous_blocked":
        return False
    active_facts = conn.execute(
        "SELECT COUNT(*) c FROM issue WHERE scope=? AND issue_type IN"
        " ('amount_unknown','consumption_kind_unknown',"
        " 'duplicate_unresolved','link_ambiguous')"
        " AND status IN ('open','pending','answered')",
        (f"event:{event['event_id']}",),
    ).fetchone()["c"]
    return active_facts == 0


def _fallback_classification(conn: sqlite3.Connection, registry: Registry,
                             issue: sqlite3.Row, post_entry) -> str:
    """仅分类未决的兜底：双配置目标类目＋provisional＋正式入账。"""
    event_id = issue["scope"].split(":", 1)[1]
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
    ).fetchone()
    target = registry.fallback_targets["classification_fallback"]
    if event["status"] == EventStatus.EXCLUDED.value:
        # 事项已排除：问题已不适用（不静默取消，保留原因）
        conn.execute("BEGIN")
        try:
            _defer_issue_in_tx(conn, issue, record=_new_fallback_record(
                issue, action="superseded_by_event_fact_fallback",
                reason=_fallback_reason(issue),
                extra={"detail": {"event_excluded":
                                  event["consumption_kind"]}}))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return "deferred"
    if event["status"] == EventStatus.DEFERRED_UNPOSTED.value:
        # 事项已被事实兜底搁置：本问题随之协调 deferred
        conn.execute("BEGIN")
        try:
            _defer_issue_in_tx(conn, issue, record=_new_fallback_record(
                issue, action="superseded_by_event_fact_fallback",
                reason=_fallback_reason(issue),
                extra={"detail": {"event_deferred_unposted": True}}))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return "deferred"
    if event["status"] == EventStatus.POSTED.value:
        if (event["classification_status"]
                == ClassificationStatus.PROVISIONAL.value
                and event["category_id"] == target):
            # 兜底终态已成立（如重开后再次兜底）：重新 deferred 形成
            # 新通知版本，不重复入账（posting_key 幂等）
            conn.execute("BEGIN")
            try:
                _defer_issue_in_tx(conn, issue, record=_new_fallback_record(
                    issue, action="classification_fallback",
                    reason=_fallback_reason(issue),
                    extra={"category_id": target,
                           "detail": {"rearm_only": True}}))
                audit(conn, action="fallback", result="rearm_notification",
                      issue_id=issue["issue_id"], event_id=event_id,
                      rule_version=registry.version)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return "deferred"
        return "skipped_event_disposed"
    if not _only_classification_missing(conn, event):
        # 复合未决不得借分类兜底入账；待事实问题兜底时协调（#8）
        return "awaiting_fact_fallback"
    transition("economic_event", EventStatus.BLOCKED.value,
               EventStatus.READY.value)
    if issue["status"] == IssueStatus.OPEN.value:
        transition("issue", IssueStatus.OPEN.value, IssueStatus.PENDING.value)
    transition("issue", IssueStatus.PENDING.value, IssueStatus.DEFERRED.value,
               context={"fallback_write_success": True})
    record = _new_fallback_record(
        issue, action="classification_fallback",
        reason=_fallback_reason(issue),
        extra={"category_id": target})
    conn.execute("BEGIN")
    try:
        if issue["status"] == IssueStatus.OPEN.value:
            conn.execute("UPDATE issue SET status=? WHERE issue_id=?",
                         (IssueStatus.PENDING.value, issue["issue_id"]))
        conn.execute(
            "UPDATE economic_event SET status=?, category_id=?,"
            " classification_status=? WHERE event_id=?",
            (EventStatus.READY.value, target,
             ClassificationStatus.PROVISIONAL.value, event_id),
        )
        post_entry(
            conn, event_id=event_id, entry_type="expense",
            category_id=target,
            classification_status=ClassificationStatus.PROVISIONAL.value,
            registry=registry, manage_transaction=False,
        )
        conn.execute(
            "UPDATE issue SET status=?, fallback_record=? WHERE issue_id=?",
            (IssueStatus.DEFERRED.value, record, issue["issue_id"]),
        )
        audit(conn, action="fallback", result="deferred",
              issue_id=issue["issue_id"], event_id=event_id,
              rule_version=registry.version,
              decision=json.dumps({"action": "classification_fallback",
                                   "category_id": target},
                                  ensure_ascii=False))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return "deferred"


def _fallback_event_deferred_unposted(conn: sqlite3.Connection,
                                      issue: sqlite3.Row) -> str:
    """事实性/关联性未决：事项 deferred_unposted，不生成分录；
    同事项其余活跃问题随之协调 deferred（#8），不静默取消。"""
    event_id = issue["scope"].split(":", 1)[1]
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)
    ).fetchone()
    if event["status"] in (EventStatus.POSTED.value,
                           EventStatus.EXCLUDED.value,
                           EventStatus.DEFERRED_UNPOSTED.value):
        return "skipped_event_disposed"
    reason = _fallback_reason(issue)
    transition("economic_event", event["status"],
               EventStatus.DEFERRED_UNPOSTED.value)
    conn.execute("BEGIN")
    try:
        conn.execute(
            "UPDATE economic_event SET status=? WHERE event_id=?",
            (EventStatus.DEFERRED_UNPOSTED.value, event_id),
        )
        _defer_issue_in_tx(conn, issue, record=_new_fallback_record(
            issue, action="event_deferred_unposted", reason=reason,
            extra={"detail": {"issue_type": issue["issue_type"]}}))
        # #8 协调：同事项其余活跃问题随之 deferred（保留触发链）
        others = conn.execute(
            "SELECT * FROM issue WHERE scope=? AND issue_id!=?"
            " AND status IN ('open','pending','answered')",
            (f"event:{event_id}", issue["issue_id"]),
        ).fetchall()
        for other in others:
            _defer_issue_in_tx(conn, other, record=_new_fallback_record(
                other, action="superseded_by_event_fact_fallback",
                reason=reason,
                extra={"detail": {"trigger_issue_id": issue["issue_id"]}}))
        audit(conn, action="fallback", result="deferred_unposted",
              issue_id=issue["issue_id"], event_id=event_id,
              decision=json.dumps(
                  {"action": "event_deferred_unposted",
                   "coordinated": [o["issue_id"] for o in others]},
                  ensure_ascii=False))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return "deferred"


def _defer_issue_in_tx(conn: sqlite3.Connection, issue: sqlite3.Row, *,
                       record: str) -> None:
    """在调用方事务内完成 pending/answered/open → deferred（兜底成功才进入）。"""
    status = issue["status"]
    if status == IssueStatus.OPEN.value:
        transition("issue", IssueStatus.OPEN.value, IssueStatus.PENDING.value)
        conn.execute("UPDATE issue SET status=? WHERE issue_id=?",
                     (IssueStatus.PENDING.value, issue["issue_id"]))
        status = IssueStatus.PENDING.value
    transition("issue", status, IssueStatus.DEFERRED.value,
               context={"fallback_write_success": True})
    conn.execute(
        "UPDATE issue SET status=?, fallback_record=? WHERE issue_id=?",
        (IssueStatus.DEFERRED.value, record, issue["issue_id"]),
    )


def _fallback_stop_routine_ask(conn: sqlite3.Connection,
                               issue: sqlite3.Row) -> str:
    """来源级问题：停止常规追问＋保留并披露最终例外；缺口保持 open。"""
    record = _new_fallback_record(
        issue, action="stop_routine_ask_keep_gap_open",
        reason=_fallback_reason(issue),
        extra={"detail": {"unresolved_scope": issue["scope"],
                          "disclosure": "缺口仍存在，等待周期例外封存"}})
    conn.execute("BEGIN")
    try:
        _defer_issue_in_tx(conn, issue, record=record)
        audit(conn, action="fallback", result="stop_routine_ask",
              issue_id=issue["issue_id"],
              decision=json.dumps({"scope": issue["scope"]},
                                  ensure_ascii=False))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return "deferred"


def _fallback_retain_original_ledger(conn: sqlite3.Connection,
                                     issue: sqlite3.Row) -> str:
    """已入账解析差异：保留原账与原投影，差异快照可追溯，等年结/新证据。"""
    event_id = issue["scope"].split(":", 1)[1]
    latest = conn.execute(
        "SELECT decision FROM audit_record WHERE event_id=?"
        " AND action='parse_observation'"
        " AND result='posted_projection_frozen'"
        " ORDER BY timestamp DESC LIMIT 1",
        (event_id,),
    ).fetchone()
    detail = {}
    if latest:
        decision = json.loads(latest["decision"])
        detail = {"new_parse_run_id": decision.get("new_snapshot_parse_run"),
                  "parser_version": decision.get("parser_version"),
                  "old_fingerprint": decision.get("old_fingerprint"),
                  "new_fingerprint": decision.get("new_fingerprint")}
    record = _new_fallback_record(
        issue, action="retain_original_ledger",
        reason=_fallback_reason(issue), extra={"detail": detail})
    conn.execute("BEGIN")
    try:
        _defer_issue_in_tx(conn, issue, record=record)
        audit(conn, action="fallback", result="retain_original_ledger",
              issue_id=issue["issue_id"], event_id=event_id,
              decision=json.dumps(detail, ensure_ascii=False))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return "deferred"


def _fallback_one_issue(conn: sqlite3.Connection, registry: Registry,
                        issue: sqlite3.Row, post_entry) -> str:
    """按问题作用域与底层事实分派兜底（不只按 issue_type 机械映射）。"""
    issue_type = issue["issue_type"]
    scope = issue["scope"]
    if issue_type in CLASSIFICATION_FALLBACK_TYPES:
        return _fallback_classification(conn, registry, issue, post_entry)
    if issue_type in FACT_FALLBACK_TYPES:
        return _fallback_event_deferred_unposted(conn, issue)
    if issue_type == "evidence_supplement":
        if scope.startswith("event:"):
            # 事项级补证：复核底层事实分流
            event_id = scope.split(":", 1)[1]
            event = conn.execute(
                "SELECT * FROM economic_event WHERE event_id=?",
                (event_id,)).fetchone()
            if _only_classification_missing(conn, event):
                return _fallback_classification(conn, registry, issue,
                                                post_entry)
            return _fallback_event_deferred_unposted(conn, issue)
        return _fallback_stop_routine_ask(conn, issue)
    if issue_type in SOURCE_FALLBACK_TYPES:
        return _fallback_stop_routine_ask(conn, issue)
    if issue_type == "parse_diff_posted_event":
        return _fallback_retain_original_ledger(conn, issue)
    # 未登记问题类型：规格错误，不默认分类兜底（不 deferred、不失败批次）
    record_exception(
        conn, level="L2", error_code="unknown_issue_type",
        scope=scope, blocking=True, retryable=False,
        final_action="spec_error_scope_blocked")
    audit(conn, action="fallback", result="unknown_issue_type",
          issue_id=issue["issue_id"],
          decision=json.dumps({"issue_type": issue_type},
                              ensure_ascii=False))
    return "unknown"


def apply_fallbacks(
    conn: sqlite3.Connection,
    registry: Registry,
    post_entry,
    *,
    due_issue_ids: list[str] | None = None,
    reason: str | None = None,
) -> dict:
    """对到期问题执行兜底（M4-B：全量映射＋L4 停写）。

    due_issue_ids：批次投递前确定并持久化的到期集合（崩溃恢复只读，
    不按当前计数倒推）；None 时按当前计数计算（反馈循环等直调场景）。
    reason 仅供月结显式标记 monthly_grace_expired，不改变提问次数。
    每问题独立事务；任一写入失败整体回滚该问题、记 L4、并停止本批
    后续一切兜底与正式写入（工作流 §12.3 L4）。
    """
    if due_issue_ids is None:
        due_issue_ids = compute_fallback_due(conn)
    result = {"deferred": [], "failed": [], "skipped": [],
              "unknown": [], "l4": None}
    token = _FALLBACK_REASON_OVERRIDE.set(reason)
    try:
        for issue_id in due_issue_ids:
            issue = conn.execute(
                "SELECT * FROM issue WHERE issue_id=?", (issue_id,)
            ).fetchone()
            if issue is None or issue["status"] not in (
                    IssueStatus.PENDING.value, IssueStatus.OPEN.value):
                continue  # 已解决/已兜底/已取消的问题不再处置
            try:
                outcome = _fallback_one_issue(conn, registry, issue, post_entry)
            except Exception as exc:  # 兜底写入失败（STATE-003/CRASH-005）
                try:
                    record_exception(
                        conn, level="L4", error_code=type(exc).__name__,
                        scope=issue["scope"], blocking=True, retryable=False,
                        final_action="stop_writes_and_recover")
                    audit(conn, action="fallback", result="write_failed",
                          issue_id=issue["issue_id"],
                          decision=json.dumps({"error": type(exc).__name__},
                                              ensure_ascii=False))
                except Exception:
                    # 保护性记录不可用不得二次抛出并掩盖原始 L4。
                    pass
                result["failed"].append(issue_id)
                result["l4"] = {"error_code": type(exc).__name__,
                                "issue_id": issue_id}
                break  # L4：停止本批后续正式写入
            if outcome == "deferred":
                result["deferred"].append(issue_id)
            elif outcome == "unknown":
                result["unknown"].append(issue_id)
            else:
                result["skipped"].append(issue_id)
        return result
    finally:
        _FALLBACK_REASON_OVERRIDE.reset(token)


def reopen_issue(conn: sqlite3.Connection, issue_id: str, *,
                 reason: str,
                 evidence_refs: list | None = None) -> str:
    """新证据或用户主动重开：resolved/deferred → open（版本+1）。

    计数（attempt/no_progress）与 deadline 不重置（版本变化不延长
    绝对期限）；历史链保留在 fallback_record.previous_fallbacks。
    """
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?", (issue_id,)
    ).fetchone()
    if issue is None or issue["status"] not in (
            IssueStatus.RESOLVED.value, IssueStatus.DEFERRED.value):
        raise ValueError(f"问题不在可重开状态: {issue_id}")
    transition("issue", issue["status"], IssueStatus.OPEN.value)
    refs = evidence_refs
    if refs is None:
        refs = json.loads(issue["evidence_refs"] or "[]")
    conn.execute(
        "UPDATE issue SET status=?, version=version+1, evidence_refs=?"
        " WHERE issue_id=?",
        (IssueStatus.OPEN.value, json.dumps(refs, ensure_ascii=False),
         issue_id),
    )
    audit(conn, action="reopen_issue", result="open",
          issue_id=issue_id,
          decision=json.dumps({"reason": reason,
                               "from_status": issue["status"],
                               "evidence_refs": refs},
                              ensure_ascii=False))
    return issue_id


# ---------------- 定向补证清单（M3-D，派生，不新增状态机/表） ----------------

SUPPLEMENT_KINDS = ("coverage_gap", "link_ambiguous",
                    "evidence_supplement", "parse_diff")


def _ensure_source_range_issue(conn: sqlite3.Connection, *,
                               issue_type: str, scope: str,
                               origin_period: str,
                               evidence_refs: list | None = None) -> str:
    """来源区间/事项级补证问题（全状态感知守卫，M4-B §9.2）。

    活跃问题复用；已 deferred/resolved/cancelled 的同范围问题：
    无新证据（派生重跑、同一缺口再次失败）不新建常规问题——
    保持原状态并返回原问题 ID；新证据重开走 reopen_issue。
    """
    existing = conn.execute(
        "SELECT issue_id, status FROM issue WHERE issue_type=? AND scope=?"
        " ORDER BY rowid DESC LIMIT 1",
        (issue_type, scope)).fetchone()
    if existing:
        if existing["status"] in ("open", "pending", "answered"):
            return existing["issue_id"]
        audit(conn, action="create_issue",
              result="suppressed_existing_terminal",
              issue_id=existing["issue_id"],
              decision=json.dumps({"scope": scope,
                                   "existing_status": existing["status"]},
                                  ensure_ascii=False))
        return existing["issue_id"]
    issue_id = new_id("iss")
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record) VALUES (?,?,?,?,0,0,0,NULL,?,1,?,NULL,NULL)",
        (issue_id, issue_type, scope, "open", origin_period,
         json.dumps(evidence_refs or [], ensure_ascii=False)),
    )
    audit(conn, action="create_issue", result=issue_type,
          issue_id=issue_id,
          decision=json.dumps({"scope": scope}, ensure_ascii=False))
    return issue_id


def request_evidence_supplement(conn: sqlite3.Connection, *,
                                issue_id: str,
                                needed_fields: list[str]) -> str:
    """把缺商品/用途/关系证据的分类问题转为定向补证（M3-D）。

    纯分类未知不得自动转补证：只有调用方（用户或回答流程）明确
    指出缺少证据时才转换。返回 evidence_supplement 问题 ID。
    """
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    if issue is None or issue["issue_type"] != "classification":
        raise ValueError(
            f"仅分类问题可转定向补证: {issue_id}")
    event_id = issue["scope"].split(":", 1)[1]
    supplement_id = _ensure_source_range_issue(
        conn, issue_type="evidence_supplement",
        scope=f"event:{event_id}",
        origin_period=issue["origin_period"])
    conn.execute(
        "UPDATE issue SET resolution=? WHERE issue_id=? AND resolution IS NULL",
        (json.dumps({"needed_fields": needed_fields,
                     "from_issue": issue_id}, ensure_ascii=False),
         supplement_id),
    )
    audit(conn, action="evidence_supplement", result="requested",
          issue_id=supplement_id, event_id=event_id,
          decision=json.dumps({"needed_fields": needed_fields,
                               "from_issue": issue_id}, ensure_ascii=False))
    return supplement_id


def _supplement_detail(conn: sqlite3.Connection, issue: sqlite3.Row,
                       *, issue_type: str) -> dict:
    """补证清单项明细（M3-007）：所需字段、事项、观察与证据引用、
    解析差异的新 parse_run 引用，使用户能直接定位补证对象。"""
    detail: dict = {"scope": issue["scope"],
                    "origin_period": issue["origin_period"]}
    if issue["resolution"]:
        needed = json.loads(issue["resolution"]).get("needed_fields")
        if needed:
            detail["needed_fields"] = needed
    if issue["scope"].startswith("event:"):
        event_id = issue["scope"].split(":", 1)[1]
        detail["event_id"] = event_id
        obs = conn.execute(
            "SELECT o.observation_id, o.evidence_ref FROM observation o"
            " JOIN event_observation eo"
            " ON o.observation_id=eo.observation_id"
            " WHERE eo.event_id=? ORDER BY o.observation_id",
            (event_id,)).fetchall()
        detail["observation_ids"] = [o["observation_id"] for o in obs]
        detail["evidence_ids"] = sorted({o["evidence_ref"] for o in obs})
    if issue_type == "parse_diff_posted_event":
        audit_row = conn.execute(
            "SELECT decision FROM audit_record"
            " WHERE event_id=? AND action='parse_observation'"
            " AND result='posted_projection_frozen'"
            " ORDER BY timestamp DESC LIMIT 1",
            (detail.get("event_id"),)).fetchone()
        if audit_row:
            decision = json.loads(audit_row["decision"])
            detail["new_parse_run_id"] = decision.get(
                "new_snapshot_parse_run")
            detail["parser_version"] = decision.get("parser_version")
            detail["old_fingerprint"] = decision.get("old_fingerprint")
            detail["new_fingerprint"] = decision.get("new_fingerprint")
    return detail


def derive_supplement_list(conn: sqlite3.Connection,
                           profile: str) -> list[dict]:
    """派生定向补证清单（M3-D）。

    来源：open/refilling 缺口（该账户存在有效覆盖合同）＋关联不明＋
    已登记补证问题＋已入账解析差异。纯分类未知不进入清单。
    清单生成对缺口补证幂等（同一活跃问题不重复生成）；
    状态即 Issue 状态；不新增互动分区。
    """
    items: list[dict] = []
    gaps = conn.execute(
        "SELECT * FROM coverage_gap WHERE status IN ('open','refilling')"
        " ORDER BY source_id, account_id, range_start").fetchall()
    for gap in gaps:
        contract = conn.execute(
            "SELECT 1 FROM source_coverage_contract WHERE source_id=?"
            " AND account_id=? AND profile=? AND superseded_at IS NULL",
            (gap["source_id"], gap["account_id"], profile)).fetchone()
        if contract is None:
            continue  # 无有效合同：保留缺口，不生成补证请求
        scope = (f"source_range:{gap['source_id']}:{gap['account_id']}:"
                 f"{gap['range_start']}:{gap['range_end']}")
        issue_id = _ensure_source_range_issue(
            conn, issue_type="evidence_supplement", scope=scope,
            origin_period=gap["range_start"][:7])
        items.append({
            "kind": "coverage_gap", "ref": gap["gap_id"],
            "detail": {"source_id": gap["source_id"],
                       "account_id": gap["account_id"],
                       "range_start": gap["range_start"],
                       "range_end": gap["range_end"],
                       "reason": gap["reason"]},
            "issue_id": issue_id,
            "status": conn.execute(
                "SELECT status FROM issue WHERE issue_id=?",
                (issue_id,)).fetchone()["status"],
        })

    listed_issue_ids = {item["issue_id"] for item in items}
    for issue_type, kind in (("link_ambiguous", "link_ambiguous"),
                             ("evidence_supplement", "evidence_supplement"),
                             ("parse_diff_posted_event", "parse_diff")):
        rows = conn.execute(
            "SELECT * FROM issue WHERE issue_type=?"
            " AND status IN ('open','pending','answered')"
            " ORDER BY issue_id", (issue_type,)).fetchall()
        for issue in rows:
            if issue["issue_id"] in listed_issue_ids:
                continue  # 同一活跃问题只出现一次
            listed_issue_ids.add(issue["issue_id"])
            items.append({
                "kind": kind, "ref": issue["issue_id"],
                "detail": _supplement_detail(conn, issue,
                                             issue_type=issue_type),
                "issue_id": issue["issue_id"],
                "status": issue["status"],
            })
    audit(conn, action="derive_supplement_list",
          result=f"items:{len(items)}",
          decision=json.dumps({"profile": profile}))
    return items
