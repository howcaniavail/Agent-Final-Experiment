"""M3-B：来源内去重、跨源关联与差额（RECON-001—009）。

对应 samples/reconcile_m3/reconcile_samples.yaml。断言最终数据库状态：
事项、关联、match_status、问题、分录与派生差额。
"""
from __future__ import annotations

import json

from conftest import inject
from test_m3_structuring import (
    _capture_with_evidence,
    _ctx,
    _order_raw,
    _order_source,
    _payment_raw,
    _payment_source,
)

from bookkeeper.services.batch import run_batch
from bookkeeper.services.reconcile import (
    compute_amount_discrepancy,
    process_observations,
)
from bookkeeper.storage import connect, migrate

PAY_TIME = "2026-12-10T10:00:00+08:00"


def _payment_record(tx_id, *, amount=5000, mon=None, merchant="沃尔玛",
                    kind="ordinary_consumption", extra=None):
    rec = {"tx_id": tx_id, "merchant": merchant, "product": "超市采买",
           "paid_at": PAY_TIME, "paid_amount_minor": amount,
           "consumption_kind": kind}
    if mon:
        rec["merchant_order_no"] = mon
    if extra:
        rec.update(extra)
    return rec


def _order_record(order_id, *, display=5000, merchant="沃尔玛",
                  status="paid"):
    return {"order_id": order_id, "merchant": merchant, "product": "超市采买",
            "ordered_at": "2026-12-09T20:00:00+08:00",
            "display_amount_minor": display, "order_status": status}


def _parse_payments(conn, tmp_path, records, *, batch="b-r"):
    source = _payment_source()
    ctx = _ctx(tmp_path, source)
    cid, _ = _capture_with_evidence(
        conn, ctx, source, raw=_payment_raw(records), batch=batch)
    from bookkeeper.services.structuring import parse_evidence
    parse_evidence(conn, ctx, source=source, capture_id=cid)


def _parse_orders(conn, tmp_path, records, *, batch="b-r-o"):
    source = _order_source()
    ctx = _ctx(tmp_path, source)
    cid, _ = _capture_with_evidence(
        conn, ctx, source, raw=_order_raw(records), batch=batch)
    from bookkeeper.services.structuring import parse_evidence
    parse_evidence(conn, ctx, source=source, capture_id=cid)


def _counts(conn):
    return {
        t: conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
        for t in ("observation", "economic_event", "event_observation",
                  "ledger_entry", "issue")
    }


# ---------------- RECON-001：真实重复消费不合并 ----------------

def test_real_duplicates_post_separately(conn, tmp_path, course_registry):
    _parse_payments(conn, tmp_path, [
        _payment_record("tx-1"), _payment_record("tx-2")])
    run_batch(conn, "b-r1", course_registry)
    assert conn.execute(
        "SELECT COUNT(*) c FROM economic_event").fetchone()["c"] == 2
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 2
    statuses = {r[0] for r in conn.execute(
        "SELECT duplicate_status FROM economic_event")}
    assert statuses == {"confirmed_not_duplicate"}


# ---------------- RECON-002：精确身份关联 ----------------

def test_exact_identity_link(conn, tmp_path, course_registry):
    _parse_orders(conn, tmp_path, [_order_record("order-1")])
    _parse_payments(conn, tmp_path, [
        _payment_record("tx-1", mon="order-1")])
    run_batch(conn, "b-r2", course_registry)
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["match_status"] == "matched_high_confidence"
    assert conn.execute(
        "SELECT COUNT(*) c FROM event_observation WHERE event_id=?",
        (event["event_id"],)).fetchone()["c"] == 2
    entry = conn.execute("SELECT * FROM ledger_entry").fetchone()
    assert entry["amount_minor"] == 5000


# ---------------- RECON-003：弱字段唯一候选不自动关联 ----------------

def test_weak_single_candidate_not_linked(conn, tmp_path, course_registry):
    _parse_orders(conn, tmp_path, [_order_record("order-1")])
    _parse_payments(conn, tmp_path, [_payment_record("tx-1")])  # 无 mon
    run_batch(conn, "b-r3", course_registry)
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["match_status"] == "unmatched"
    # 未关联消费路径：门槛满足可入账
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
    # 弱候选只审计
    weak = conn.execute(
        "SELECT COUNT(*) c FROM audit_record"
        " WHERE action='link_candidate_weak'").fetchone()["c"]
    assert weak == 1


# ---------------- RECON-004：多候选只阻断相关事项 ----------------

def test_multi_claim_blocks_only_related(conn, tmp_path, course_registry):
    _parse_orders(conn, tmp_path, [_order_record("order-1")])
    _parse_payments(conn, tmp_path, [
        _payment_record("tx-1", mon="order-1"),
        _payment_record("tx-2", mon="order-1"),
        _payment_record("tx-3", merchant="家乐福"),
    ])
    summary = run_batch(conn, "b-r4", course_registry)
    blocked = conn.execute(
        "SELECT * FROM economic_event"
        " WHERE match_status='ambiguous_blocked'").fetchall()
    assert len(blocked) == 2
    for event in blocked:
        assert event["status"] == "blocked"
    issues = conn.execute(
        "SELECT * FROM issue WHERE issue_type='link_ambiguous'").fetchall()
    assert len(issues) == 2
    # 无冲突支付照常入账
    posted = conn.execute(
        "SELECT COUNT(*) c FROM economic_event WHERE status='posted'"
    ).fetchone()["c"]
    assert posted == 1
    assert summary["result"] == "completed_with_open_issues"


# ---------------- RECON-005：任意 link_key 不产生关联 ----------------

def test_link_key_does_not_link(conn, tmp_path, course_registry):
    order = dict(_order_record("order-9"))
    order["link_key"] = "order-9"
    _parse_orders(conn, tmp_path, [order])
    payment = _payment_record("tx-1")
    payment["link_key"] = "order-9"  # 无 merchant_order_no
    _parse_payments(conn, tmp_path, [payment])
    run_batch(conn, "b-r5", course_registry)
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["match_status"] == "unmatched"
    # link_key 只进 raw_fields
    obs = conn.execute(
        "SELECT * FROM observation WHERE record_type='payment'").fetchone()
    assert "link_key" in json.loads(obs["raw_fields"])["record"]
    assert "link_key" not in json.loads(obs["normalized_fields"])


# ---------------- RECON-006：100/98 差额派生 ----------------

def test_discrepancy_100_98(conn, tmp_path, course_registry):
    _parse_orders(conn, tmp_path, [_order_record("order-1", display=10000)])
    _parse_payments(conn, tmp_path, [
        _payment_record("tx-1", amount=9800, mon="order-1")])
    run_batch(conn, "b-r6", course_registry)
    entry = conn.execute("SELECT * FROM ledger_entry").fetchone()
    assert entry["amount_minor"] == 9800
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    result = compute_amount_discrepancy(conn, event["event_id"])
    assert result["status"] == "computed"
    assert result["difference_minor"] == 200
    assert result["order_display_amount_minor"] == 10000
    assert result["paid_amount_minor"] == 9800
    assert result["rule_version"] == "m3-discrepancy-1.0"
    assert len(result["evidence_ids"]) == 2
    audit = conn.execute(
        "SELECT decision FROM audit_record"
        " WHERE action='amount_discrepancy'").fetchone()
    payload = json.loads(audit["decision"])
    assert payload["difference_minor"] == 200
    assert payload["rule_version"] == "m3-discrepancy-1.0"
    assert "discount" not in json.dumps(payload).lower()


# ---------------- RECON-007：差额未知情形 ----------------

def test_discrepancy_unknown_cases(conn, tmp_path, course_registry):
    # a. 无关联订单 → unknown_no_order
    _parse_payments(conn, tmp_path / "a", [_payment_record("tx-a")],
                    batch="b-r7a")
    run_batch(conn, "b-r7a", course_registry)
    event_a = conn.execute("SELECT * FROM economic_event").fetchone()
    result = compute_amount_discrepancy(conn, event_a["event_id"])
    assert result["status"] == "unknown_no_order"
    assert result["difference_minor"] is None


def test_discrepancy_unknown_amount(conn, tmp_path, course_registry):
    # b. 订单金额缺失 → unknown_amount（绝不写 0）
    order = _order_record("order-1")
    del order["display_amount_minor"]
    _parse_orders(conn, tmp_path, [order])
    _parse_payments(conn, tmp_path, [
        _payment_record("tx-1", mon="order-1")])
    run_batch(conn, "b-r7b", course_registry)
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["match_status"] == "matched_high_confidence"
    result = compute_amount_discrepancy(conn, event["event_id"])
    assert result["status"] == "unknown_amount"
    assert result["difference_minor"] is None


def test_discrepancy_currency_mismatch(conn, course_registry):
    # c. 币种不一致 → currency_mismatch
    inject(conn, record_type="order", platform="taobao",
           record_id="order-1",
           normalized={"merchant": "沃尔玛", "display_amount_minor": 10000,
                       "ordered_at": "2026-12-09T20:00:00+08:00",
                       "currency": "CNY"})
    inject(conn, record_type="payment", record_id="tx-1",
           normalized={"merchant": "沃尔玛", "product": "超市采买",
                       "paid_at": PAY_TIME, "paid_amount_minor": 9800,
                       "consumption_kind": "ordinary_consumption",
                       "merchant_order_no": "order-1", "currency": "USD"})
    process_observations(conn)
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["match_status"] == "matched_high_confidence"
    result = compute_amount_discrepancy(conn, event["event_id"])
    assert result["status"] == "currency_mismatch"
    assert result["difference_minor"] is None


# ---------------- RECON-008：重放幂等 ----------------

def test_replay_no_duplicate_links_events_entries(conn, tmp_path,
                                                  course_registry):
    _parse_orders(conn, tmp_path, [_order_record("order-1")])
    _parse_payments(conn, tmp_path, [_payment_record("tx-1", mon="order-1")])
    run_batch(conn, "b-r8", course_registry)
    before = _counts(conn)
    run_batch(conn, "b-r8", course_registry)
    run_batch(conn, "b-r8", course_registry)
    assert _counts(conn) == before


# ---------------- RECON-009：关联结果与处理顺序无关 ----------------

def _aggregate_state(conn):
    events = conn.execute(
        "SELECT match_status, status, amount_minor FROM economic_event"
        " ORDER BY match_status, status, amount_minor").fetchall()
    return {
        "events": [tuple(e) for e in events],
        "links": conn.execute(
            "SELECT COUNT(*) c FROM event_observation").fetchone()["c"],
        "entries": conn.execute(
            "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"],
        "issues": conn.execute(
            "SELECT COUNT(*) c FROM issue WHERE issue_type='link_ambiguous'"
        ).fetchone()["c"],
    }


def test_link_result_order_independent(conn, tmp_path, course_registry):
    order = {"merchant": "沃尔玛", "product": "超市采买",
             "ordered_at": "2026-12-09T20:00:00+08:00",
             "display_amount_minor": 5000}
    p1 = {"merchant": "沃尔玛", "product": "超市采买", "paid_at": PAY_TIME,
          "paid_amount_minor": 5000,
          "consumption_kind": "ordinary_consumption",
          "merchant_order_no": "order-x"}
    p2 = dict(p1)

    # 顺序一：订单 → 支付1 → 支付2
    inject(conn, record_type="order", platform="taobao",
           record_id="order-x", normalized=order)
    inject(conn, record_type="payment", record_id="tx-1", normalized=p1)
    inject(conn, record_type="payment", record_id="tx-2", normalized=p2)
    process_observations(conn)
    state_a = _aggregate_state(conn)

    # 顺序二：支付2 → 支付1 → 订单（独立数据库）
    conn2 = connect(tmp_path / "second.db")
    migrate(conn2)
    inject(conn2, record_type="payment", record_id="tx-2", normalized=p2)
    inject(conn2, record_type="payment", record_id="tx-1", normalized=p1)
    inject(conn2, record_type="order", platform="taobao",
           record_id="order-x", normalized=order)
    process_observations(conn2)
    state_b = _aggregate_state(conn2)

    assert state_a == state_b
    # 两笔声明同一订单的支付全部进入冲突路径，无人胜出
    assert state_a["links"] == 2  # 每个 blocked 事项仅含自身支付观察
    assert all(e[0] == "ambiguous_blocked" for e in state_a["events"])
    conn2.close()
