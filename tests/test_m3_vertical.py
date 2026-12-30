"""M3 最终最小垂直验收（VERT-001—004）。

对应 samples/vertical_m3/vertical_samples.yaml。端到端合成样本：
原始证据 → 解析器 → 观察 → 精确关联 → 事项 → 分类 → 正式分录
→ 差额查询 → 重放幂等 → 跨格式身份归属；无先例本笔先例；
先例冲突不任选；来源缺口不记零支出。
"""
from __future__ import annotations

import json

from test_m3_structuring import (
    _capture_with_evidence,
    _ctx,
    _order_source,
    _payment_raw,
)

from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.adapters.mock_taobao import MockTaobaoAdapter
from bookkeeper.domain.models import ParsedObservation, ParseResult
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import run_batch
from bookkeeper.services.capture import declare_coverage, register_gap
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.interaction import (
    answer_issue,
    derive_supplement_list,
)
from bookkeeper.services.reconcile import compute_amount_discrepancy
from bookkeeper.services.rules import load_registry
from bookkeeper.services.structuring import (
    PARSER_REGISTRY,
    parse_evidence,
    register_parser,
)
from bookkeeper.config import Profile

RANGE = ("2026-12-01", "2026-12-22")


def _full_ctx(tmp_path, registry, *, order_records, payment_records):
    taobao = SourceConfig(
        source_id="taobao", account_id="acc-1", source_type="order",
        adapter=MockTaobaoAdapter({"orders": [
            {"range": list(RANGE),
             "response": {"declared_count": len(order_records),
                          "records": order_records}}]}),
        coverage_start="2026-12-01")
    alipay = SourceConfig(
        source_id="alipay", account_id="pay-1", source_type="payment",
        adapter=MockLingguangAdapter({"queries": [
            {"range": list(RANGE),
             "answer": {"status": "ok",
                        "declared_count": len(payment_records),
                        "source_total_minor": sum(
                            r["paid_amount_minor"]
                            for r in payment_records),
                        "records": payment_records}}]}),
        coverage_start="2026-12-01",
        order_account_scope=[("taobao", "acc-1")])
    return RunContext(
        registry=registry,
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[taobao, alipay])


def _counts(conn):
    return {t: conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
            for t in ("observation", "economic_event", "ledger_entry")}


# ---------------- VERT-001：完整可信链 ----------------

def test_full_trusted_chain_100_98(conn, tmp_path, course_registry):
    ctx = _full_ctx(
        tmp_path, course_registry,
        order_records=[{
            "order_id": "order-v1", "merchant": "沃尔玛",
            "product": "超市采买",
            "ordered_at": "2026-12-09T20:00:00+08:00",
            "display_amount_minor": 10000, "order_status": "paid"}],
        payment_records=[{
            "tx_id": "tx-v1", "merchant": "沃尔玛", "product": "超市采买",
            "paid_at": "2026-12-10T10:00:00+08:00",
            "paid_amount_minor": 9800,
            "consumption_kind": "ordinary_consumption",
            "merchant_order_no": "order-v1"}])
    summary = run_batch(conn, "b-v1", course_registry, context=ctx,
                        collect_until=RANGE[1])
    assert summary["result"] == "completed"

    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["match_status"] == "matched_high_confidence"
    assert event["status"] == "posted"
    entry = conn.execute("SELECT * FROM ledger_entry").fetchone()
    assert entry["amount_minor"] == 9800  # 实付入账
    result = compute_amount_discrepancy(conn, event["event_id"])
    assert result["status"] == "computed"
    assert result["difference_minor"] == 200

    # 同证据重放：不新增观察/事项/分录
    before = _counts(conn)
    run_batch(conn, "b-v1", course_registry, context=ctx,
              collect_until=RANGE[1])
    assert _counts(conn) == before

    # 跨格式证据：列名变化（trade_no）＋稳定 ID 相同 → 同一观察/事项
    def parse_v11(raw_bytes, *, platform, account):
        payload = json.loads(raw_bytes.decode("utf-8"))
        observations = []
        for i, rec in enumerate(payload["records"]):
            observations.append(ParsedObservation(
                record_type="payment", platform=platform, account=account,
                platform_record_id=rec["trade_no"],
                raw_location=f"records[{i}]",
                raw_fields={"record": rec, "location": f"records[{i}]"},
                normalized_fields={
                    "merchant": rec["merchant"], "product": rec["product"],
                    "paid_at": rec["paid_at"],
                    "paid_amount_minor": rec["paid_amount_minor"],
                    "consumption_kind": rec["consumption_kind"],
                    "merchant_order_no": rec.get("merchant_order_no")},
                field_confidence={}, parse_warnings=[]))
        return ParseResult(
            parser_version="mock-lingguang-payment-1.1",
            source_type="payment", declared_range=payload.get("range"),
            declared_count=payload.get("declared_count"),
            source_total_minor=payload.get("source_total_minor"),
            empty_declared=bool(payload.get("empty_declared", False)),
            adapter_warnings=[], observations=observations)

    register_parser("payment", "mock-lingguang-payment-1.1", parse_v11)
    try:
        source = [s for s in ctx.sources if s.source_type == "payment"][0]
        changed = {"trade_no": "tx-v1", "merchant": "沃尔玛",
                   "product": "超市采买",
                   "paid_at": "2026-12-10T10:00:00+08:00",
                   "paid_amount_minor": 9800,
                   "consumption_kind": "ordinary_consumption",
                   "merchant_order_no": "order-v1",
                   "extra_column": "new-format"}
        cid, ev2 = _capture_with_evidence(
            conn, ctx, source,
            raw=_payment_raw([changed], source_total_minor=9800),
            batch="b-v1b", parser_version="mock-lingguang-payment-1.1")
        parse_evidence(conn, ctx, source=source, capture_id=cid)
    finally:
        del PARSER_REGISTRY[("payment", "mock-lingguang-payment-1.1")]
    after = _counts(conn)
    assert after == before  # 同一观察/事项，无新增
    assert ev2 != conn.execute(
        "SELECT evidence_ref FROM observation"
        " WHERE record_type='payment'").fetchone()["evidence_ref"]
    assert conn.execute(
        "SELECT COUNT(*) c FROM parse_run").fetchone()["c"] == 3


# ---------------- VERT-002：无先例事项只存本笔先例 ----------------

def test_no_precedent_single_confirmation_only(conn, course_registry):
    rules_before = len(load_registry(Profile.COURSE).rules)
    from conftest import inject
    inject(conn, record_type="payment", record_id="tx-v2",
           normalized={"merchant": "陌生商户V", "product": "不明物品V",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-v2", course_registry)
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='classification'").fetchone()
    assert issue is not None  # 规则未命中 → 集中问题
    result = answer_issue(conn, course_registry, issue["issue_id"],
                          category="CO-SHOPPING")  # 只确认本笔
    assert result == "resolved"
    rows = conn.execute(
        "SELECT * FROM classification_precedent").fetchall()
    assert len(rows) == 1 and rows[0]["scope"] == "single_event"
    assert len(load_registry(Profile.COURSE).rules) == rules_before


# ---------------- VERT-003：先例冲突不任选、不丢弃 ----------------

def test_vertical_precedent_conflict_not_auto_picked(conn, course_registry):
    from conftest import inject
    # 先建立来源问题（先例的 source_issue_id 外键需要真实 issue）
    conn.execute(
        "INSERT INTO issue (issue_id, issue_type, scope, status,"
        " blocking_flag, attempt_count, no_progress_count, deadline,"
        " origin_period, version, evidence_refs, resolution,"
        " fallback_record) VALUES ('iss-v3','classification','event:seed',"
        " 'resolved',1,1,0,NULL,'2026-12',1,'[]',NULL,NULL)")
    for pid, target in (("pre-v3a", "CO-FOOD"), ("pre-v3b", "CO-DAILY")):
        conn.execute(
            "INSERT INTO classification_precedent (precedent_id, profile,"
            " scope, event_id, context_json, context_fingerprint,"
            " target_category_id, source_issue_id, source_answer_version,"
            " confirmed_at, effective_start, version, status, hit_count,"
            " created_at, updated_at)"
            " VALUES (?, 'course','scenario',NULL,?, ?,?, 'iss-v3',1,"
            " '2026-12-20','2026-12-20',1,'active',0,"
            " '2026-12-20T00:00:00+08:00','2026-12-20T00:00:00+08:00')",
            (pid, json.dumps({"merchant": "冲突商户V"},
                             ensure_ascii=False),
             f"fp-{pid}", target))
    inject(conn, record_type="payment", record_id="tx-v3",
           normalized={"merchant": "冲突商户V", "product": "不明",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-v3", course_registry)
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["category_id"] is None
    assert event["status"] == "blocked"
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue"
        " WHERE issue_type='precedent_conflict'").fetchone()["c"] == 1
    # 双方先例均保留，未被丢弃或采用
    assert conn.execute(
        "SELECT COUNT(*) c FROM classification_precedent"
        " WHERE status='active'").fetchone()["c"] == 2


# ---------------- VERT-004：来源缺口不记零支出、不静默丢弃 ----------------

def test_vertical_gap_not_zero_expense(conn, tmp_path, course_registry):
    declare_coverage(conn, declaration_id="decl-v4", profile="course",
                     sources=[{
                         "source_id": "taobao", "account_id": "acc-1",
                         "source_type": "order", "account_owner": "user",
                         "payment_methods_covered": ["alipay"],
                         "coverage_start": "2026-12-01",
                         "coverage_status": "declared_complete",
                         "known_limitations": []}])
    ctx = _full_ctx(
        tmp_path, course_registry,
        order_records=[{
            "order_id": "order-v4", "merchant": "沃尔玛",
            "product": "超市采买",
            "ordered_at": "2026-12-09T20:00:00+08:00",
            "display_amount_minor": 1000, "order_status": "paid"}],
        payment_records=[{
            "tx_id": "tx-v4", "merchant": "沃尔玛", "product": "超市采买",
            "paid_at": "2026-12-10T10:00:00+08:00",
            "paid_amount_minor": 1000,
            "consumption_kind": "ordinary_consumption",
            "merchant_order_no": "order-v4"}])
    summary = run_batch(conn, "b-v4", course_registry, context=ctx,
                        collect_until=RANGE[1])
    assert summary["result"] == "completed"
    # 已声明来源出现 open 缺口（采集后被发现）：不记零支出、不静默丢弃
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-15", range_end="2026-12-18",
                 reason="auth_expired")
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
    items = derive_supplement_list(conn, "course")
    gap_items = [i for i in items if i["kind"] == "coverage_gap"]
    assert len(gap_items) == 1
    assert gap_items[0]["detail"]["range_start"] == "2026-12-15"
    assert gap_items[0]["detail"]["range_end"] == "2026-12-18"
