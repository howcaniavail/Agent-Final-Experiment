"""M1 最小垂直闭环：注入 → 结构化 → 关联 → 分类 → 入账 → 重放幂等。

对应 M1 验收：一条合成消费能从观察记录形成正式分录；重放不产生重复分录。
"""
from conftest import inject

from bookkeeper.services.batch import run_batch

PAYMENT = {
    "merchant": "沃尔玛",
    "product": "超市采买",
    "paid_at": "2026-12-20T10:00:00+08:00",
    "paid_amount_minor": 5000,
    # 支付侧记录的消费平台商户订单号（M3-B：精确关联唯一依据，
    # 取代 M1/M2 的 link_key 直通）
    "merchant_order_no": "order-001",
    "consumption_kind": "ordinary_consumption",
}
ORDER = {
    "merchant": "沃尔玛",
    "ordered_at": "2026-12-19T20:00:00+08:00",
    "display_amount_minor": 5000,
}


def test_vertical_loop_post_and_replay(conn, course_registry):
    inject(conn, record_type="order", platform="taobao",
           record_id="order-001", normalized=ORDER)
    inject(conn, record_type="payment", record_id="tx-001",
           normalized=PAYMENT)

    summary = run_batch(conn, "weekly-2026-W51", course_registry)
    assert summary["result"] == "completed"
    entries = conn.execute("SELECT * FROM ledger_entry").fetchall()
    assert len(entries) == 1
    assert entries[0]["amount_minor"] == 5000
    assert entries[0]["accounting_period"] == "2026-12"
    event = conn.execute(
        "SELECT category_id FROM economic_event"
    ).fetchone()
    assert event["category_id"] == "CO-FOOD"  # course 配置命中 COURSE-005

    # 重放同批次：复用原批次，不产生重复分录
    summary2 = run_batch(conn, "weekly-2026-W51", course_registry)
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM economic_event"
    ).fetchone()["c"] == 1

    # 重复注入同一观察：不生成新观察/事项
    inject(conn, record_type="payment", record_id="tx-001",
           normalized=PAYMENT)
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation WHERE record_type='payment'"
    ).fetchone()["c"] == 1


def test_paid_amount_preferred_over_display(conn, course_registry):
    """IDENTITY-004：订单 100 元、支付 98 元 → 按 98 入账，差额留痕。"""
    order = dict(ORDER, display_amount_minor=10000)
    payment = dict(PAYMENT, paid_amount_minor=9800,
                   merchant_order_no="order-002")
    inject(conn, record_type="order", platform="taobao",
           record_id="order-002", normalized=order)
    inject(conn, record_type="payment", record_id="tx-002",
           normalized=payment)
    run_batch(conn, "weekly-2026-W51b", course_registry)
    entry = conn.execute("SELECT * FROM ledger_entry").fetchone()
    assert entry["amount_minor"] == 9800
    audit_rows = conn.execute(
        "SELECT decision FROM audit_record WHERE action='amount_discrepancy'"
    ).fetchall()
    assert len(audit_rows) == 1
    assert "200" in audit_rows[0]["decision"]


def test_real_duplicate_not_merged(conn, course_registry):
    """IDENTITY-001：同商户同时间同金额两笔真实消费 → 两个事项两条分录。"""
    for i in (1, 2):
        inject(conn, record_type="payment", record_id=f"tx-dup-{i}",
               normalized={
                   "merchant": "便利店",
                   "paid_at": "2026-12-20T12:00:00+08:00",
                   "paid_amount_minor": 1500,
                   "consumption_kind": "ordinary_consumption",
                   "category_hint": "超市采买",
               })
    run_batch(conn, "weekly-2026-W51c", course_registry)
    assert conn.execute(
        "SELECT COUNT(*) c FROM economic_event"
    ).fetchone()["c"] == 2
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"] == 2
    # 疑似重复只记候选审计，不影响入账
    candidates = conn.execute(
        "SELECT COUNT(*) c FROM audit_record"
        " WHERE action='suspected_duplicate_candidate'"
    ).fetchone()["c"]
    assert candidates >= 1
