"""分类规则命中与双配置隔离。

对应样本：CLASS-CO-005、CLASS-PE-006、CLASS-INT-008、DUAL-004（部分）。
"""
from conftest import inject

from bookkeeper.domain.enums import EventStatus
from bookkeeper.services.batch import run_batch


def test_course_rule_hit(conn, course_registry):
    """CLASS-CO-005：超市采买 → CO-FOOD。"""
    inject(conn, record_type="payment", record_id="tx-c1",
           normalized={
               "merchant": "沃尔玛",
               "product": "超市采买",
               "paid_at": "2026-12-20T10:00:00+08:00",
               "paid_amount_minor": 1000,
               "consumption_kind": "ordinary_consumption",
           })
    run_batch(conn, "c1", course_registry)
    event = conn.execute(
        "SELECT category_id, status FROM economic_event"
    ).fetchone()
    assert event["category_id"] == "CO-FOOD"
    assert event["status"] == EventStatus.POSTED.value


def test_personal_rule_hit(conn, personal_registry):
    """CLASS-PE-006：沃尔玛 → PE-FOOD。"""
    inject(conn, record_type="payment", record_id="tx-p1",
           normalized={
               "merchant": "沃尔玛",
               "product": "超市采买",
               "paid_at": "2026-12-20T10:00:00+08:00",
               "paid_amount_minor": 1000,
               "consumption_kind": "ordinary_consumption",
           })
    run_batch(conn, "p1", personal_registry)
    event = conn.execute(
        "SELECT category_id FROM economic_event"
    ).fetchone()
    assert event["category_id"] == "PE-FOOD"


def test_course_does_not_hit_personal_rule(conn, course_registry):
    """DUAL-004：党费在 course 不命中 PERSONAL-011。"""
    inject(conn, record_type="payment", record_id="tx-d4",
           normalized={
               "merchant": "党费收缴",
               "product": "党费",
               "paid_at": "2026-12-20T10:00:00+08:00",
               "paid_amount_minor": 2000,
               "consumption_kind": "ordinary_consumption",
           })
    run_batch(conn, "d4", course_registry)
    event = conn.execute(
        "SELECT category_id, status FROM economic_event"
    ).fetchone()
    # course 无党费规则：进互动而非命中备用金
    assert event["category_id"] != "PE-RESERVE"
    assert event["status"] == EventStatus.BLOCKED.value


def test_undetermined_kind_not_posted(conn, course_registry):
    """CLASS-INT-008：无法判断消费属性 → 不按普通消费入账。"""
    inject(conn, record_type="payment", record_id="tx-u9",
           normalized={
               "merchant": "某商户",
               "paid_at": "2026-12-20T10:00:00+08:00",
               "paid_amount_minor": 800,
               "consumption_kind": "undetermined",
           })
    run_batch(conn, "u9", course_registry)
    event = conn.execute(
        "SELECT consumption_kind, status FROM economic_event"
    ).fetchone()
    assert event["consumption_kind"] == "undetermined"
    assert event["status"] == EventStatus.BLOCKED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"] == 0


def test_cancelled_order_excluded(conn, course_registry):
    """CLASS-INT-009：已取消订单明确排除，不计支出。"""
    inject(conn, record_type="order", platform="taobao",
           record_id="order-c1",
           normalized={
               "merchant": "某店",
               "ordered_at": "2026-12-19T10:00:00+08:00",
               "order_status": "cancelled",
               "display_amount_minor": 5000,
           })
    run_batch(conn, "cx1", course_registry)
    event = conn.execute(
        "SELECT status FROM economic_event"
    ).fetchone()
    assert event["status"] == EventStatus.EXCLUDED.value
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry"
    ).fetchone()["c"] == 0
