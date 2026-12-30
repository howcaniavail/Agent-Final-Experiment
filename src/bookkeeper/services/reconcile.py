"""确定性关联与经济事项生成（M3-B）。

口径（M3 实施设计 0.10 §7、§8）：
- 两阶段：先对全部待处理支付做冲突预扫描，再按确定性排序写出；
  关联结果与处理顺序无关（不由 rowid 决定归属）；
- 精确关联唯一依据：merchant_order_no（支付侧记录的消费平台商户
  订单号）＋账户作用域唯一（来源配置声明或候选账户动态唯一）＋
  预扫描中该订单仅被一笔支付声明；
- 弱字段候选（商户/金额/时间窗）只生成疑似候选审计，不关联不阻断；
- link_key 生产语义退役：关联器不读取 link_key；
- 差额为派生查询结果（compute_amount_discrepancy），不落入
  economic_event；支付平台明细金额优先于订单显示金额，差额不解释
  为优惠（SHARED-003）。
"""
from __future__ import annotations

import json
import sqlite3

from bookkeeper.domain.enums import (
    ClassificationStatus,
    DuplicateStatus,
    EventStatus,
    EventType,
    MatchStatus,
)
from bookkeeper.domain.timeutil import accounting_period, iso, now, parse
from bookkeeper.services.helpers import audit, new_id
from bookkeeper.state.machines import transition

EXCLUDED_ORDER_STATUSES = {"cancelled", "unpaid", "pay_failed"}
DISCREPANCY_RULE_VERSION = "m3-discrepancy-1.0"


def _norm(row: sqlite3.Row) -> dict:
    return json.loads(row["normalized_fields"])


_AMOUNT_BASES = {
    "payment_screenshot", "exported_bill", "platform_detail",
    "user_specified", "order_display",
}


def _amount_evidence(normalized: dict, amount: int | None) -> tuple[str | None, bool]:
    """把受控认定依据映射到 paid gate；非法依据不得提权。

    平台旧输入没有 recognition_basis 时完全沿用 platform_detail 默认。
    截图和用户确认必须带受控 persistence 写入的内部 True；订单展示金额
    永远不等于实付确认，即使普通输入伪造内部布尔值也不采用。
    """
    if amount is None:
        return None, False
    if "recognition_basis" not in normalized:
        return "platform_detail", True
    basis = normalized.get("recognition_basis")
    if basis not in _AMOUNT_BASES:
        return "order_display", False
    if basis == "order_display":
        return basis, False
    if basis in {"payment_screenshot", "user_specified"}:
        return basis, normalized.get("paid_amount_confirmed") is True
    return basis, True


def _create_event(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    business_time: str,
    amount_minor: int | None,
    amount_status: str,
    recognition_basis: str | None,
    consumption_kind: str,
    match_status: str,
    duplicate_status: str,
    status: str,
    observation_ids: list[str],
    paid_amount_confirmed: bool = True,
    currency: str = "CNY",
) -> str:
    event_id = new_id("evt")
    period = accounting_period(parse(business_time))
    conn.execute(
        "INSERT INTO economic_event (event_id, event_type, business_time,"
        " amount_minor, currency, amount_status, recognition_basis,"
        " consumption_kind, match_status, personal_consumption_confirmed,"
        " paid_amount_confirmed, duplicate_status, classification_status,"
        " category_id, status, origin_period)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            event_id, event_type, business_time, amount_minor, currency,
            amount_status, recognition_basis, consumption_kind, match_status,
            1, int(paid_amount_confirmed), duplicate_status,
            ClassificationStatus.UNCLASSIFIED.value, None, status, period,
        ),
    )
    for oid in observation_ids:
        conn.execute(
            "INSERT INTO event_observation (event_id, observation_id)"
            " VALUES (?,?)",
            (event_id, oid),
        )
    audit(conn, action="create_event", result=status, event_id=event_id)
    return event_id


def _move_event(conn: sqlite3.Connection, event_id: str,
                current: str, target: str) -> None:
    transition("economic_event", current, target)
    conn.execute(
        "UPDATE economic_event SET status=? WHERE event_id=?",
        (target, event_id),
    )


def _ensure_event_issue(conn: sqlite3.Connection, *,
                        issue_type: str, event_id: str,
                        origin_period: str,
                        reason: str | None = None) -> str:
    """事项级问题（去重）；只阻断本事项。"""
    active = conn.execute(
        "SELECT issue_id FROM issue WHERE issue_type=?"
        " AND scope=? AND status IN ('open','pending','answered')",
        (issue_type, f"event:{event_id}")).fetchone()
    if active:
        return active["issue_id"]
    issue_id = new_id("iss")
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record) VALUES (?,?,?,?,1,0,0,NULL,?,1,'[]',NULL,NULL)",
        (issue_id, issue_type, f"event:{event_id}", "open",
         origin_period),
    )
    audit(conn, action="create_issue", result=issue_type,
          issue_id=issue_id, event_id=event_id,
          decision=json.dumps({"reason": reason}, ensure_ascii=False))
    return issue_id


def _ensure_link_issue(conn: sqlite3.Connection, *,
                       event_id: str, origin_period: str,
                       reason: str) -> str:
    """关联冲突问题（去重）。"""
    return _ensure_event_issue(conn, issue_type="link_ambiguous",
                               event_id=event_id,
                               origin_period=origin_period, reason=reason)


def _resolve_order(orders_by_key: dict, merchant_order_no: str,
                   scope: list | None) -> tuple[str, sqlite3.Row | None]:
    """解析 merchant_order_no 对应的订单候选。

    scope 为来源配置声明的 (platform, account) 列表：空集合=全部走
    弱候选路径（M3-004）；多元素即作用域不可唯一解析；None 时动态
    解析——候选账户不唯一同样不可自动关联（M3 实施设计 §7.1）。
    """
    if scope is not None:
        if len(scope) == 0:
            return "none", None
        if len(scope) != 1:
            return "scope_ambiguous", None
        key = (scope[0][0], scope[0][1], merchant_order_no)
        order = orders_by_key.get(key)
        return ("found", order) if order is not None else ("none", None)
    candidates = [row for (pf, ac, _rid), row in orders_by_key.items()
                  if _rid == merchant_order_no]
    if not candidates:
        return "none", None
    accounts = {(r["platform"], r["account"]) for r in candidates}
    if len(accounts) > 1:
        return "scope_ambiguous", None
    return "found", candidates[0]


def process_observations(conn: sqlite3.Connection, *,
                         order_scope: dict | None = None,
                         observation_ids: list[str] | None = None) -> list[str]:
    """把未关联事项的观察处理为经济事项，返回新建事项 ID 列表。

    order_scope：{(payment_platform, payment_account):
                  [(order_platform, order_account), ...]}，由 run_batch
    按来源配置传入；None 时动态解析账户唯一性。
    """
    created: list[str] = []
    query = (
        "SELECT * FROM observation WHERE observation_id NOT IN"
        " (SELECT observation_id FROM event_observation)")
    params: list[str] = []
    if observation_ids is not None:
        if not observation_ids:
            return []
        placeholders = ",".join("?" for _ in observation_ids)
        query += f" AND observation_id IN ({placeholders})"
        params.extend(observation_ids)
    query += " ORDER BY identity_key"  # 确定性顺序，与插入顺序无关
    unprocessed = conn.execute(query, params).fetchall()

    payments = [o for o in unprocessed if o["record_type"] == "payment"]
    refunds = [o for o in unprocessed if o["record_type"] == "refund"]
    orders = [o for o in unprocessed if o["record_type"] == "order"]
    # 预扫描必须纳入全部订单观察（含历史已关联），否则新支付与历史
    # 声明之间的冲突会被绕过并重复入账（M3-001）
    all_orders = conn.execute(
        "SELECT * FROM observation WHERE record_type='order'"
        " AND platform_record_id IS NOT NULL").fetchall()
    orders_by_key = {
        (o["platform"], o["account"], o["platform_record_id"]): o
        for o in all_orders
    }

    # ---- 阶段一：冲突预扫描（不创建任何关联或事项）----
    claims: dict[str, list[sqlite3.Row]] = {}
    scope_conflicts: dict[str, str] = {}   # payment_obs_id -> reason
    for p in payments:
        n = _norm(p)
        mon = n.get("merchant_order_no")
        if not mon:
            continue
        scope = (order_scope or {}).get((p["platform"], p["account"]))
        status, order = _resolve_order(orders_by_key, mon, scope)
        if status == "scope_ambiguous":
            scope_conflicts[p["observation_id"]] = (
                f"order_scope_not_unique:{mon}")
        elif status == "found":
            linked = conn.execute(
                "SELECT event_id FROM event_observation"
                " WHERE observation_id=?",
                (order["observation_id"],)).fetchone()
            if linked is not None:
                # 订单已存在关联支付：新声明一律进冲突路径（M3-001）
                scope_conflicts[p["observation_id"]] = (
                    f"order_already_claimed:{order['observation_id']}"
                    f":{linked['event_id']}")
            else:
                claims.setdefault(order["observation_id"], []).append(p)
    pairs: dict[str, sqlite3.Row] = {}
    multi_conflicts: dict[str, str] = {}
    for order_id, claimants in claims.items():
        if len(claimants) > 1:
            for p in claimants:
                multi_conflicts[p["observation_id"]] = (
                    f"order_claimed_by_multiple_payments:{order_id}")
        else:
            pairs[claimants[0]["observation_id"]] = conn.execute(
                "SELECT * FROM observation WHERE observation_id=?",
                (order_id,)).fetchone()

    # ---- 阶段二：确定性写出 ----
    for obs in payments:
        n = _norm(obs)
        paid = n.get("paid_amount_minor")
        recognition_basis, paid_amount_confirmed = _amount_evidence(n, paid)
        # 关联冲突判断必须先于 undetermined 提前返回（M3-001R）：
        # 消费属性未知不得绕过 order_already_claimed 等冲突路径
        conflict_reason = (scope_conflicts.get(obs["observation_id"])
                           or multi_conflicts.get(obs["observation_id"]))
        if conflict_reason:
            kind = n.get("consumption_kind", "ordinary_consumption")
            event_id = _create_event(
                conn,
                event_type=EventType.CONSUMPTION.value,
                business_time=n["paid_at"],
                amount_minor=paid,
                amount_status="confirmed" if paid is not None else "unknown",
                recognition_basis=recognition_basis,
                consumption_kind=kind,
                match_status=MatchStatus.AMBIGUOUS_BLOCKED.value,
                duplicate_status=DuplicateStatus.UNCHECKED.value,
                status=EventStatus.CANDIDATE.value,
                observation_ids=[obs["observation_id"]],
                paid_amount_confirmed=paid_amount_confirmed,
                currency=n.get("currency", "CNY"),
            )
            event = conn.execute(
                "SELECT origin_period FROM economic_event WHERE event_id=?",
                (event_id,)).fetchone()
            _move_event(conn, event_id, EventStatus.CANDIDATE.value,
                        EventStatus.EVALUATING.value)
            _move_event(conn, event_id, EventStatus.EVALUATING.value,
                        EventStatus.BLOCKED.value)
            _ensure_link_issue(conn, event_id=event_id,
                               origin_period=event["origin_period"],
                               reason=conflict_reason)
            if kind == "undetermined":
                # 事实问题同步登记，用户可清事实；关联冲突独立保持阻断
                _ensure_event_issue(
                    conn, issue_type="consumption_kind_unknown",
                    event_id=event_id,
                    origin_period=event["origin_period"],
                    reason="undetermined_with_link_conflict")
            audit(conn, action="link", result="ambiguous_blocked",
                  event_id=event_id,
                  decision=json.dumps({"reason": conflict_reason},
                                      ensure_ascii=False))
            created.append(event_id)
            continue

        if n.get("consumption_kind") == "undetermined":
            # 无法判断消费属性：保持候选，由统一重评处理；
            # 缺金额时 paid_amount_confirmed=0、recognition_basis=NULL（M1-007）
            _create_event(
                conn,
                event_type=EventType.CONSUMPTION.value,
                business_time=n["paid_at"],
                amount_minor=paid,
                amount_status="confirmed" if paid is not None else "unknown",
                recognition_basis=recognition_basis,
                consumption_kind="undetermined",
                match_status=MatchStatus.UNMATCHED.value,
                duplicate_status=DuplicateStatus.UNCHECKED.value,
                status=EventStatus.CANDIDATE.value,
                observation_ids=[obs["observation_id"]],
                paid_amount_confirmed=paid_amount_confirmed,
                currency=n.get("currency", "CNY"),
            )
            continue

        linked_order = pairs.get(obs["observation_id"])
        observation_ids = [obs["observation_id"]]
        match_status = MatchStatus.UNMATCHED.value
        if linked_order is None and not n.get("merchant_order_no"):
            # 决策表第 2 行：无 merchant_order_no 时弱字段候选只审计，
            # 不关联、不阻断（哪怕唯一候选）
            merchant = n.get("merchant")
            if merchant and merchant != "unknown":
                for o in orders:
                    if _norm(o).get("merchant") == merchant:
                        audit(
                            conn, action="link_candidate_weak",
                            result="candidate_only",
                            decision=json.dumps(
                                {"payment_observation_id":
                                     obs["observation_id"],
                                 "order_observation_id":
                                     o["observation_id"],
                                 "basis": "weak_fields_only"},
                                ensure_ascii=False))
                        break
        if linked_order is not None:
            observation_ids.append(linked_order["observation_id"])
            match_status = MatchStatus.MATCHED_HIGH.value
            order_n = _norm(linked_order)
            display = order_n.get("display_amount_minor")
            paid = n.get("paid_amount_minor")
            if display is not None and paid is not None and display != paid:
                # 差额单独留痕，不解释为优惠（SHARED-003）
                audit(
                    conn,
                    action="amount_discrepancy",
                    result="recorded",
                    decision=json.dumps(
                        {"display_amount_minor": display,
                         "paid_amount_minor": paid,
                         "difference_minor": display - paid,
                         "currency": order_n.get("currency", "CNY"),
                         "order_observation_id":
                             linked_order["observation_id"],
                         "payment_observation_id": obs["observation_id"],
                         "evidence_ids": [linked_order["evidence_ref"],
                                          obs["evidence_ref"]],
                         "reason": "order_payment_pair",
                         "rule_version": DISCREPANCY_RULE_VERSION},
                        ensure_ascii=False),
                )

        # 疑似重复候选：同商户同金额同分钟的其它事项只记审计，不合并
        if n.get("merchant") and n.get("paid_amount_minor") is not None:
            rows = conn.execute(
                "SELECT event_id, business_time, amount_minor"
                " FROM economic_event WHERE amount_minor=?",
                (n["paid_amount_minor"],),
            ).fetchall()
            for r in rows:
                if n.get("paid_at") and \
                        r["business_time"][:16] == n["paid_at"][:16]:
                    audit(
                        conn,
                        action="suspected_duplicate_candidate",
                        result="candidate_only",
                        event_id=r["event_id"],
                        decision=json.dumps(
                            {"new_observation": obs["observation_id"],
                             "basis": "same merchant/amount/minute"},
                            ensure_ascii=False),
                        )

        # 缺金额必须显式 unknown（M1-001）；重复状态统一 unchecked，
        # 由 re_evaluate_event 按稳定 ID 齐备性确定性确认（M3-B）
        event_id = _create_event(
            conn,
            event_type=EventType.CONSUMPTION.value,
            business_time=n["paid_at"],
            amount_minor=paid,
            amount_status="confirmed" if paid is not None else "unknown",
            recognition_basis=recognition_basis,
            consumption_kind=n.get("consumption_kind", "ordinary_consumption"),
            match_status=match_status,
            duplicate_status=DuplicateStatus.UNCHECKED.value,
            status=EventStatus.EVALUATING.value,
            observation_ids=observation_ids,
            paid_amount_confirmed=paid_amount_confirmed,
            currency=n.get("currency", "CNY"),
        )
        if match_status == MatchStatus.MATCHED_HIGH.value:
            audit(conn, action="link", result="matched_high_confidence",
                  event_id=event_id,
                  decision=json.dumps(
                      {"merchant_order_no": n.get("merchant_order_no"),
                       "order_observation_id":
                           linked_order["observation_id"]},
                      ensure_ascii=False))
        created.append(event_id)

    # M5A：每条退款观察形成一个独立 refund 事项；商户订单号关联、
    # 金额校验与分配由 refunds.allocate_refund 在普通消费入账后执行。
    for obs in refunds:
        n = _norm(obs)
        if not n.get("refunded_at"):
            raise ValueError(
                f"退款缺少 refunded_at: {obs['observation_id']}")
        amount = n.get("refund_amount_minor")
        recognition_basis, paid_amount_confirmed = _amount_evidence(n, amount)
        event_id = _create_event(
            conn, event_type=EventType.REFUND.value,
            business_time=n["refunded_at"], amount_minor=amount,
            amount_status="confirmed" if amount is not None else "unknown",
            recognition_basis=recognition_basis,
            consumption_kind="refund", match_status=MatchStatus.UNMATCHED.value,
            duplicate_status=DuplicateStatus.CONFIRMED_NOT_DUPLICATE.value,
            status=EventStatus.EVALUATING.value,
            observation_ids=[obs["observation_id"]],
            paid_amount_confirmed=paid_amount_confirmed,
            currency=n.get("currency", "CNY"),
        )
        audit(conn, action="refund_observation", result="event_created",
              event_id=event_id,
              decision=json.dumps({
                  "observation_id": obs["observation_id"],
                  "refund_type": n.get("refund_type"),
              }, ensure_ascii=False))
        created.append(event_id)

    # 明确非支出的订单：取消/未支付/支付失败 → excluded（SHARED-002）
    for obs in orders:
        # 已被支付事项关联的订单不再单独处置
        linked = conn.execute(
            "SELECT 1 FROM event_observation WHERE observation_id=?",
            (obs["observation_id"],)).fetchone()
        if linked:
            continue
        n = _norm(obs)
        if n.get("order_status") in EXCLUDED_ORDER_STATUSES:
            event_id = _create_event(
                conn,
                event_type=EventType.CONSUMPTION.value,
                business_time=n.get("ordered_at") or iso(now()),
                amount_minor=0,
                amount_status="confirmed",
                recognition_basis=None,
                consumption_kind="ordinary_consumption",
                match_status=MatchStatus.UNMATCHED.value,
                duplicate_status=DuplicateStatus.CONFIRMED_NOT_DUPLICATE.value,
                status=EventStatus.CANDIDATE.value,
                observation_ids=[obs["observation_id"]],
            )
            _move_event(conn, event_id, EventStatus.CANDIDATE.value,
                        EventStatus.EXCLUDED.value)
            audit(conn, action="exclude_event",
                  result=n["order_status"], event_id=event_id)
    return created


def process_observation_subset(conn: sqlite3.Connection, *,
                               observation_ids: list[str],
                               order_scope: dict | None = None) -> list[str]:
    """兼容包装器：只关联指定的新观察，返回新建事项 ID。"""
    return process_observations(
        conn, order_scope=order_scope, observation_ids=observation_ids)


# ---------------- 差额派生查询（M3-B；不写 economic_event 冗余列） ----------------

def compute_amount_discrepancy(conn: sqlite3.Connection,
                               event_id: str) -> dict:
    """订单显示金额与实付金额的派生差额（M3 实施设计 §8）。

    difference_minor = order_display_amount_minor - paid_amount_minor。
    无关联订单/任一金额未知 → 未知（不写 0）；币种不一致不计算。
    """
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (event_id,)).fetchone()
    if event is None:
        raise ValueError(f"事项不存在: {event_id}")
    obs = conn.execute(
        "SELECT o.* FROM observation o"
        " JOIN event_observation eo ON o.observation_id=eo.observation_id"
        " WHERE eo.event_id=?", (event_id,)).fetchall()
    orders = [o for o in obs if o["record_type"] == "order"]
    payments = [o for o in obs if o["record_type"] == "payment"]
    order = orders[0] if orders else None
    payment = payments[0] if payments else None
    order_n = _norm(order) if order else {}
    pay_n = _norm(payment) if payment else {}

    result = {
        "event_id": event_id,
        "order_display_amount_minor": order_n.get("display_amount_minor"),
        "paid_amount_minor": pay_n.get("paid_amount_minor"),
        "difference_minor": None,
        "currency": event["currency"],
        "order_observation_id": order["observation_id"] if order else None,
        "payment_observation_id":
            payment["observation_id"] if payment else None,
        "evidence_ids": [o["evidence_ref"] for o in obs],
        "rule_version": DISCREPANCY_RULE_VERSION,
        "status": "unknown_no_order",
    }
    if (event["match_status"] != MatchStatus.MATCHED_HIGH.value
            or order is None or payment is None):
        return result

    currencies = {c for c in (order_n.get("currency"),
                              pay_n.get("currency")) if c}
    if len(currencies) > 1:
        result["status"] = "currency_mismatch"
        return result
    if currencies:
        result["currency"] = next(iter(currencies))

    display = order_n.get("display_amount_minor")
    paid = pay_n.get("paid_amount_minor")
    if display is None or paid is None:
        result["status"] = "unknown_amount"
        return result
    result["difference_minor"] = display - paid
    result["status"] = "computed"
    return result


def list_amount_discrepancies(conn: sqlite3.Connection) -> list[dict]:
    """全部有一对一关联可能的事项的差额派生结果。"""
    rows = conn.execute(
        "SELECT event_id FROM economic_event"
        " WHERE event_type='consumption' ORDER BY event_id").fetchall()
    return [compute_amount_discrepancy(conn, r["event_id"]) for r in rows]
