"""M3 审查探针（M3-001—007，审查发现先转化为失败测试再修复）。

M3-001 跨批次订单声明冲突（P0）；M3-002 关键字段警告进完整性判断；
M3-003 回答校验前置与事务化；M3-004 空 order_account_scope 走弱候选；
M3-005 迁移 DDL/钩子实际语义断言；M3-006 枚举符合性负向校验；
M3-007 补证清单明细可执行。
"""
from __future__ import annotations

import json

import pytest
from conftest import inject
from test_m3_structuring import (
    _capture_with_evidence,
    _ctx,
    _order_source,
    _payment_raw,
    _payment_source,
)

from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import get_or_create_batch, run_batch
from bookkeeper.services.capture import (
    get_or_create_capture,
    register_gap,
    run_capture,
)
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.interaction import (
    answer_issue,
    derive_supplement_list,
    request_evidence_supplement,
)
from bookkeeper.services.reconcile import process_observations
from bookkeeper.storage.conformance import ConformanceError, check_conformance

PAY_TIME = "2026-12-10T10:00:00+08:00"


def _payment_norm(tx_ref="order-x", **over):
    norm = {"merchant": "沃尔玛", "product": "超市采买",
            "paid_at": PAY_TIME, "paid_amount_minor": 5000,
            "consumption_kind": "ordinary_consumption",
            "merchant_order_no": tx_ref}
    norm.update(over)
    return norm


ORDER_NORM = {"merchant": "沃尔玛", "product": "超市采买",
              "ordered_at": "2026-12-09T20:00:00+08:00",
              "display_amount_minor": 5000, "order_status": "paid"}


# ---------------- M3-001（P0）：跨批次订单声明冲突 ----------------

def test_m3_001_cross_batch_order_claim_conflict(conn, course_registry):
    # 批次一：订单 order-x＋支付 tx-1 → 精确关联并入账
    inject(conn, record_type="order", platform="taobao",
           record_id="order-x", normalized=ORDER_NORM)
    inject(conn, record_type="payment", record_id="tx-1",
           normalized=_payment_norm())
    run_batch(conn, "b-m3001a", course_registry)
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1

    # 批次二：新支付 tx-2 声明同一 order-x → 必须进冲突路径
    inject(conn, record_type="payment", record_id="tx-2",
           normalized=_payment_norm())
    summary = run_batch(conn, "b-m3001b", course_registry)
    events = conn.execute(
        "SELECT * FROM economic_event ORDER BY rowid").fetchall()
    assert len(events) == 2
    second = events[1]
    assert second["match_status"] == "ambiguous_blocked"
    assert second["status"] == "blocked"
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='link_ambiguous'"
        " AND scope=?", (f"event:{second['event_id']}",)).fetchone()
    assert issue is not None
    # 分录仍只有 1 条：不得退化为未关联消费重复入账
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
    # M4-C：本批唯一新事项被冲突阻断 → 等待用户反馈（非终态）
    assert summary["result"] == "awaiting_feedback"
    assert conn.execute(
        "SELECT finished_at FROM batch WHERE batch_key='b-m3001b'"
    ).fetchone()["finished_at"] is None


def test_m3_001_cross_batch_order_independent(conn, course_registry):
    # 颠倒批次内插入顺序复验：先 tx-2 后 tx-1（第二笔仍须冲突）
    inject(conn, record_type="order", platform="taobao",
           record_id="order-x", normalized=ORDER_NORM)
    inject(conn, record_type="payment", record_id="tx-2",
           normalized=_payment_norm())
    run_batch(conn, "b-m3001c", course_registry)
    inject(conn, record_type="payment", record_id="tx-1",
           normalized=_payment_norm())
    run_batch(conn, "b-m3001d", course_registry)
    statuses = sorted(
        (e["match_status"], e["status"]) for e in conn.execute(
            "SELECT match_status, status FROM economic_event"))
    assert statuses == [("ambiguous_blocked", "blocked"),
                        ("matched_high_confidence", "posted")]
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


# ---------------- M3-002：关键字段警告进完整性判断 ----------------

def test_m3_002_missing_amount_fails_integrity(conn, tmp_path):
    adapter = MockLingguangAdapter({"queries": [
        {"range": ["2026-12-01", "2026-12-15"],
         "answer": {"status": "ok", "declared_count": 1,
                    "source_total_minor": 0,
                    "records": [{
                        "tx_id": "tx-bad", "merchant": "沃尔玛",
                        "product": "超市采买", "paid_at": PAY_TIME,
                        "consumption_kind": "ordinary_consumption"}]}}]})
    source = SourceConfig(
        source_id="alipay", account_id="pay-1", source_type="payment",
        adapter=adapter, coverage_start="2026-12-01")
    ctx = RunContext(
        registry=None,
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[source])
    get_or_create_batch(conn, "b-m3002", "weekly")
    cid, _ = get_or_create_capture(
        conn, batch_key="b-m3002", source_id="alipay", account_id="pay-1",
        range_start="2026-12-01", range_end="2026-12-15",
        capture_purpose="scheduled",
        parser_version="mock-lingguang-payment-1.0")
    result = run_capture(conn, ctx, source, cid)

    assert result == "failed"
    rec = conn.execute(
        "SELECT * FROM capture_record WHERE capture_id=?",
        (cid,)).fetchone()
    assert rec["validation_status"] == "failed"
    # 缺关键字段登记缺口，验证游标不推进
    gap = conn.execute("SELECT * FROM coverage_gap").fetchone()
    assert gap is not None
    assert conn.execute(
        "SELECT validated_cursor FROM source_cursor"
        " WHERE source_id='alipay'").fetchone()["validated_cursor"] is None
    # 不产生观察，更不得产生零金额或确定金额分录
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0


# ---------------- M3-003：非法 precedent_scope 不卡死问题 ----------------

def test_m3_003_invalid_scope_keeps_pending(conn, course_registry):
    inject(conn, record_type="payment", record_id="tx-m3003",
           normalized={"merchant": "陌生商户", "product": "不明物品",
                       "paid_at": PAY_TIME, "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-m3003", course_registry)
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='classification'").fetchone()

    with pytest.raises(ValueError, match="非法先例适用范围"):
        answer_issue(conn, course_registry, issue["issue_id"],
                     category="CO-FOOD", precedent_scope="bogus")
    # 校验前置：问题仍为 pending，无任何先例写入
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?",
        (issue["issue_id"],)).fetchone()
    assert issue["status"] == "pending"
    assert conn.execute(
        "SELECT COUNT(*) c FROM classification_precedent"
    ).fetchone()["c"] == 0
    # 随后合法回答可正常 resolved
    result = answer_issue(conn, course_registry, issue["issue_id"],
                          category="CO-FOOD")
    assert result == "resolved"
    assert conn.execute(
        "SELECT COUNT(*) c FROM classification_precedent"
    ).fetchone()["c"] == 1


# ---------------- M3-004：空 order_account_scope 走弱候选 ----------------

def test_m3_004_empty_scope_unmatched_not_blocked(conn, course_registry):
    inject(conn, record_type="order", platform="taobao",
           record_id="order-1", normalized=ORDER_NORM)
    inject(conn, record_type="payment", record_id="tx-1",
           normalized=_payment_norm("order-1"))
    process_observations(
        conn, order_scope={("alipay", "acc-1"): []})
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["match_status"] == "unmatched"
    assert event["status"] != "blocked"
    assert not conn.execute(
        "SELECT 1 FROM issue WHERE issue_type='link_ambiguous'").fetchone()
    # 满足门槛时正常入账
    run_batch(conn, "b-m3004", course_registry)
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1


# ---------------- M3-005：迁移 DDL 持久化、钩子回滚、整体可重入 ----------------

def test_m3_005_ddl_persists_hook_rollback(tmp_path, monkeypatch):
    import importlib
    import shutil

    from bookkeeper.storage import connect, migrate
    migrate_module = importlib.import_module("bookkeeper.storage.migrate")

    db = tmp_path / "t.db"
    conn = connect(db)
    v2dir = tmp_path / "v2mig"
    v2dir.mkdir()
    for f in ("0001_init.sql", "0002_m2.sql"):
        shutil.copy(migrate_module.MIGRATIONS_DIR / f, v2dir / f)
    migrate(conn, migrations_dir=v2dir)

    def bad_hook(c):
        raise RuntimeError("injected")

    monkeypatch.setitem(migrate_module.PY_MIGRATIONS, 3, bad_hook)
    with pytest.raises(RuntimeError):
        migrate(conn)
    # 实际语义：DDL 已持久化（可重入的前提），数据重建与版本登记回滚
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    for t in ("parse_run", "classification_precedent",
              "source_coverage_contract"):
        assert t in tables
    assert 3 not in {r[0] for r in conn.execute(
        "SELECT version FROM schema_migrations")}
    monkeypatch.undo()
    assert migrate(conn) == [3, 4, 5]        # 重跑幂等成功并继续应用 0004
    assert migrate(conn) == []
    conn.close()


# ---------------- M3-006：枚举符合性负向校验 ----------------

def _rebuild_table_without_enum(conn, table, column, drop_value):
    """重建表并移除 CHECK 中的一个枚举值（模拟 Schema 被削弱）。"""
    ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone()[0]
    assert drop_value in ddl
    weakened = ddl.replace(f",'{drop_value}'", "").replace(
        f"'{drop_value}',", "")
    # 其余位置（如复合 CHECK）残留的该值一并清除
    weakened = weakened.replace(f"'{drop_value}'", "'__removed__'")
    # 剥离行尾注释（注释中的枚举字样不构成 CHECK 约束）
    weakened = "\n".join(
        line.split("--", 1)[0] for line in weakened.splitlines())
    assert f"'{drop_value}'" not in weakened
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(f"ALTER TABLE {table} RENAME TO {table}_orig")
    conn.execute(weakened)
    conn.execute(f"INSERT INTO {table} SELECT * FROM {table}_orig")
    conn.execute(f"DROP TABLE {table}_orig")
    conn.execute("PRAGMA foreign_keys=ON")


@pytest.mark.parametrize("table,column,drop_value", [
    ("parse_run", "status", "failed_deterministic"),
    ("classification_precedent", "scope", "scenario"),
    ("classification_precedent", "status", "retired"),
])
def test_m3_006_enum_conformance_negative(conn, table, column, drop_value):
    _rebuild_table_without_enum(conn, table, column, drop_value)
    with pytest.raises(ConformanceError):
        check_conformance(conn)


# ---------------- M3-007：补证清单明细可执行 ----------------

def test_m3_007_supplement_details_actionable(conn, tmp_path,
                                              course_registry):
    # a. 分类转补证：明细含所需字段
    inject(conn, record_type="payment", record_id="tx-m3007",
           normalized={"merchant": "陌生商户", "product": "unknown",
                       "paid_at": PAY_TIME, "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-m3007", course_registry)
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='classification'").fetchone()
    request_evidence_supplement(conn, issue_id=issue["issue_id"],
                                needed_fields=["product"])
    # b. 关联不明：明细含事项与证据引用
    inject(conn, record_type="order", platform="taobao",
           record_id="order-x", normalized=ORDER_NORM)
    inject(conn, record_type="payment", record_id="tx-1",
           normalized=_payment_norm())
    run_batch(conn, "b-m3007b", course_registry)
    inject(conn, record_type="payment", record_id="tx-2",
           normalized=_payment_norm())
    run_batch(conn, "b-m3007c", course_registry)

    items = derive_supplement_list(conn, "course")
    by_kind = {}
    for item in items:
        by_kind.setdefault(item["kind"], []).append(item)

    supp = by_kind["evidence_supplement"][0]
    assert supp["detail"]["needed_fields"] == ["product"]
    link = by_kind["link_ambiguous"][0]
    assert link["detail"]["event_id"].startswith("evt-")
    assert link["detail"]["observation_ids"]
    assert link["detail"]["evidence_ids"]

    # c. 已入账解析差异：明细含字段摘要与新 parse_run 引用
    from bookkeeper.services.structuring import parse_evidence
    source = SourceConfig(
        source_id="alipay", account_id="acc-1", source_type="payment",
        adapter=object(), coverage_start="2026-12-01")
    ctx = _ctx(tmp_path, source)
    changed = {"tx_id": "tx-1", "merchant": "家乐福", "product": "超市采买",
               "paid_at": PAY_TIME, "paid_amount_minor": 5000,
               "consumption_kind": "ordinary_consumption"}
    cid, _ = _capture_with_evidence(
        conn, ctx, source, raw=_payment_raw([changed]), batch="b-m3007d")
    parse_evidence(conn, ctx, source=source, capture_id=cid)
    items = derive_supplement_list(conn, "course")
    diff = [i for i in items if i["kind"] == "parse_diff"]
    assert diff
    assert diff[0]["detail"]["event_id"]
    assert diff[0]["detail"]["new_parse_run_id"]

    # 重复派生幂等
    assert len(derive_supplement_list(conn, "course")) == len(items)


# ---------------- M3-001R（P0 回归）：undetermined 声明不得绕过冲突 ----------------

def test_m3_001r_undetermined_claim_stays_conflicted(conn, course_registry):
    """历史已关联订单＋新支付消费属性未知＋回答普通消费＋后续跑批：
    第二事项必须始终保持 ambiguous_blocked / blocked，分录始终 1 条。"""
    # 批次一：订单 order-x＋普通支付 tx-1 → 正常关联入账
    inject(conn, record_type="order", platform="taobao",
           record_id="order-x", normalized=ORDER_NORM)
    inject(conn, record_type="payment", record_id="tx-1",
           normalized=_payment_norm())
    run_batch(conn, "b-r1a", course_registry)
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1

    # 批次二：tx-2 声明同一订单，消费属性 undetermined
    inject(conn, record_type="payment", record_id="tx-2",
           normalized=_payment_norm(consumption_kind="undetermined"))
    run_batch(conn, "b-r1b", course_registry)
    event2 = conn.execute(
        "SELECT * FROM economic_event ORDER BY rowid DESC").fetchone()
    assert event2["match_status"] == "ambiguous_blocked"
    assert event2["status"] == "blocked"
    link_issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='link_ambiguous'"
        " AND scope=?", (f"event:{event2['event_id']}",)).fetchone()
    assert link_issue is not None

    # 回答消费属性问题（普通消费）：事实可清，关联冲突不得解除
    kind_issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='consumption_kind_unknown'"
        " AND scope=? AND status='pending'",
        (f"event:{event2['event_id']}",)).fetchone()
    assert kind_issue is not None
    result = answer_issue(conn, course_registry, kind_issue["issue_id"],
                          consumption_kind="ordinary_consumption")
    assert result == "resolved"

    # 后续跑批：事项保持 ambiguous_blocked / blocked，分录仍只有 1 条
    summary = run_batch(conn, "b-r1c", course_registry)
    event2 = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (event2["event_id"],)).fetchone()
    assert event2["match_status"] == "ambiguous_blocked"
    assert event2["status"] == "blocked"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
    assert summary["result"] == "completed_with_open_issues"


def test_m3_001r_same_batch_mixed_kind_conflict(conn, course_registry):
    """同批混合：普通支付与 undetermined 支付声明同一订单，
    两笔全部进冲突路径，无人入账。"""
    inject(conn, record_type="order", platform="taobao",
           record_id="order-x", normalized=ORDER_NORM)
    inject(conn, record_type="payment", record_id="tx-1",
           normalized=_payment_norm())
    inject(conn, record_type="payment", record_id="tx-2",
           normalized=_payment_norm(consumption_kind="undetermined"))
    run_batch(conn, "b-r1d", course_registry)
    events = conn.execute("SELECT * FROM economic_event").fetchall()
    assert len(events) == 2
    for event in events:
        assert event["match_status"] == "ambiguous_blocked"
        assert event["status"] == "blocked"
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue"
        " WHERE issue_type='link_ambiguous'").fetchone()["c"] == 2
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0
