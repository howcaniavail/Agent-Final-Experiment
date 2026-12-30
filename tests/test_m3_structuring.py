"""M3-A：结构化与解析重放（STRUCT-001—008）。

对应 samples/structuring/structuring_samples.yaml。断言最终数据库状态：
parse_run（含完整快照）、观察身份、缺口原因、已入账投影保护。
"""
from __future__ import annotations

import json

import pytest
from conftest import inject

from bookkeeper.adapters.mock_taobao import MockTaobaoAdapter
from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import get_or_create_batch, run_batch
from bookkeeper.services.capture import get_or_create_capture
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.rules import load_registry
from bookkeeper.services.structuring import (
    PARSER_REGISTRY,
    compute_identity_key,
    default_parser_version,
    parse_evidence,
    register_parser,
)

R1 = ("2026-12-01", "2026-12-15")


def _ctx(tmp_path, source):
    return RunContext(
        registry=load_registry(Profile.COURSE),
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[source])


def _order_source(adapter=None):
    return SourceConfig(
        source_id="taobao", account_id="acc-1", source_type="order",
        adapter=adapter or object(), coverage_start="2026-12-01")


def _payment_source(adapter=None):
    return SourceConfig(
        source_id="alipay", account_id="pay-1", source_type="payment",
        adapter=adapter or object(), coverage_start="2026-12-01")


def _capture_with_evidence(conn, ctx, source, *, raw: bytes,
                           batch="b-s", start=R1[0], end=R1[1],
                           parser_version=None):
    """不走适配器：直接建立采集记录并保存原始证据（解析只读本地证据）。"""
    version = parser_version or default_parser_version(source.source_type)
    get_or_create_batch(conn, batch, "weekly")
    cid, _ = get_or_create_capture(
        conn, batch_key=batch, source_id=source.source_id,
        account_id=source.account_id, range_start=start, range_end=end,
        capture_purpose="scheduled", parser_version=version)
    evidence_id = ctx.evidence_store.save(
        conn, capture_id=cid, source_id=source.source_id,
        account_id=source.account_id, batch_key=batch,
        range_start=start, range_end=end, parser_version=version,
        raw_bytes=raw)
    conn.execute(
        "UPDATE capture_record SET evidence_id=? WHERE capture_id=?",
        (evidence_id, cid))
    return cid, evidence_id


def _order_raw(records, *, start=R1[0], end=R1[1], **envelope):
    payload = {"range": [start, end], "declared_count": len(records),
               "empty_declared": False, "records": records, "warnings": []}
    payload.update(envelope)
    return json.dumps(payload, ensure_ascii=False).encode()


def _payment_raw(records, *, start=R1[0], end=R1[1], **envelope):
    payload = {"range": [start, end], "declared_count": len(records),
               "source_total_minor": None, "empty_declared": False,
               "records": records, "warnings": []}
    payload.update(envelope)
    return json.dumps(payload, ensure_ascii=False).encode()


FULL_ORDER = {
    "order_id": "order-1", "merchant": "沃尔玛", "product": "超市采买",
    "ordered_at": "2026-12-10T10:00:00+08:00",
    "display_amount_minor": 5000, "order_status": "paid",
}


# ---------------- STRUCT-001：原始证据生成标准观察 ----------------

def test_raw_evidence_becomes_standard_observation(conn, tmp_path):
    source = _order_source()
    ctx = _ctx(tmp_path, source)
    cid, evidence_id = _capture_with_evidence(
        conn, ctx, source, raw=_order_raw([FULL_ORDER]))
    outcome = parse_evidence(conn, ctx, source=source, capture_id=cid)
    assert outcome.ok and outcome.parsed_count == 1

    obs = conn.execute("SELECT * FROM observation").fetchone()
    assert obs["platform_record_id"] == "order-1"
    assert obs["identity_key"] == compute_identity_key(
        "taobao", "acc-1", "order", "order-1")
    assert obs["evidence_ref"] == evidence_id
    assert obs["capture_id"] == cid

    run = conn.execute("SELECT * FROM parse_run").fetchone()
    assert run["status"] == "succeeded"
    payload = json.loads(run["result_payload"])
    snap = payload["observations"][0]
    for key in ("raw_location", "observation_id", "identity_key",
                "fingerprint", "record_type", "platform", "account",
                "platform_record_id", "raw_fields", "normalized_fields",
                "field_confidence", "parse_warnings"):
        assert key in snap, f"快照缺字段: {key}"
    assert snap["observation_id"] == obs["observation_id"]
    assert snap["normalized_fields"]["merchant"] == "沃尔玛"


# ---------------- STRUCT-002：缺字段显式未知并产生警告 ----------------

def test_missing_fields_explicit_unknown_with_warnings(conn, tmp_path):
    source = _order_source()
    ctx = _ctx(tmp_path, source)
    cid, _ = _capture_with_evidence(
        conn, ctx, source, raw=_order_raw([{"order_id": "order-1"}]))
    outcome = parse_evidence(conn, ctx, source=source, capture_id=cid)
    assert outcome.ok  # 字段级警告不使整批失败

    obs = conn.execute("SELECT * FROM observation").fetchone()
    normalized = json.loads(obs["normalized_fields"])
    assert normalized["merchant"] == "unknown"
    assert normalized["display_amount_minor"] is None
    warnings = json.loads(obs["parse_warnings"])
    assert "missing_field:merchant" in warnings
    assert "missing_field:display_amount_minor" in warnings
    confidence = json.loads(obs["field_confidence"])
    assert confidence["merchant"] == 0.0


# ---------------- STRUCT-003：失败 / 空区间 / 截断严格区分 ----------------

def test_parse_failure_vs_empty_vs_truncation(conn, tmp_path):
    source = _order_source()

    # a. JSON 损坏 → failed_deterministic + parse_failed 缺口语义
    ctx = _ctx(tmp_path / "a", source)
    cid, _ = _capture_with_evidence(conn, ctx, source, raw=b"{corrupt-json",
                                    batch="b-a")
    outcome = parse_evidence(conn, ctx, source=source, capture_id=cid)
    assert not outcome.ok and outcome.gap_reason == "parse_failed"
    run = conn.execute(
        "SELECT * FROM parse_run WHERE capture_id=?", (cid,)).fetchone()
    assert run["status"] == "failed_deterministic"

    # b. 合法空区间 → succeeded 零观察
    ctx = _ctx(tmp_path / "b", source)
    cid, _ = _capture_with_evidence(
        conn, ctx, source,
        raw=_order_raw([], declared_count=0, empty_declared=True),
        batch="b-b")
    outcome = parse_evidence(conn, ctx, source=source, capture_id=cid)
    assert outcome.ok and outcome.parsed_count == 0
    run = conn.execute(
        "SELECT * FROM parse_run WHERE capture_id=?", (cid,)).fetchone()
    assert run["status"] == "succeeded"

    # c. 声明笔数与记录数不一致 → failed_deterministic + truncated
    ctx = _ctx(tmp_path / "c", source)
    cid, _ = _capture_with_evidence(
        conn, ctx, source, raw=_order_raw([FULL_ORDER], declared_count=2),
        batch="b-c")
    outcome = parse_evidence(conn, ctx, source=source, capture_id=cid)
    assert not outcome.ok and outcome.gap_reason == "truncated"
    run = conn.execute(
        "SELECT * FROM parse_run WHERE capture_id=?", (cid,)).fetchone()
    assert run["status"] == "failed_deterministic"

    # 失败证据不得产生观察（失败不为零的反面：失败也不产生记录）
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0


# ---------------- STRUCT-004：同证据同版本重放复用 ----------------

def test_same_version_replay_reuses_parse_run(conn, tmp_path):
    source = _order_source()
    ctx = _ctx(tmp_path, source)
    cid, _ = _capture_with_evidence(
        conn, ctx, source, raw=_order_raw([FULL_ORDER]))
    first = parse_evidence(conn, ctx, source=source, capture_id=cid)
    snapshot_before = conn.execute(
        "SELECT result_payload FROM parse_run").fetchone()["result_payload"]
    second = parse_evidence(conn, ctx, source=source, capture_id=cid)

    assert first.ok and second.ok
    assert not first.reused and second.reused
    assert conn.execute(
        "SELECT COUNT(*) c FROM parse_run").fetchone()["c"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1
    # 终态 result_payload 不被覆盖
    assert conn.execute(
        "SELECT result_payload FROM parse_run").fetchone()[
            "result_payload"] == snapshot_before


# ---------------- STRUCT-005：新版本重放不调用适配器 ----------------

def test_new_version_replay_uses_local_evidence_only(conn, tmp_path):
    adapter = MockTaobaoAdapter({"orders": []})
    source = _order_source(adapter=adapter)
    ctx = _ctx(tmp_path, source)
    cid, _ = _capture_with_evidence(
        conn, ctx, source, raw=_order_raw([FULL_ORDER]))
    parse_evidence(conn, ctx, source=source, capture_id=cid)

    register_parser("order", "mock-taobao-order-1.1",
                    PARSER_REGISTRY[("order", "mock-taobao-order-1.0")])
    try:
        outcome = parse_evidence(conn, ctx, source=source, capture_id=cid,
                                 parser_version="mock-taobao-order-1.1")
    finally:
        del PARSER_REGISTRY[("order", "mock-taobao-order-1.1")]
    assert outcome.ok
    assert adapter.calls == []  # 未重新采集
    assert conn.execute(
        "SELECT COUNT(*) c FROM parse_run").fetchone()["c"] == 2
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1


# ---------------- STRUCT-006：格式变化＋稳定 ID → 同一观察 ----------------

def test_format_change_same_stable_id_same_observation(conn, tmp_path):
    source = _payment_source()
    ctx = _ctx(tmp_path, source)
    payment = {"tx_id": "tx-1", "merchant": "沃尔玛", "product": "超市采买",
               "paid_at": "2026-12-10T10:00:00+08:00",
               "paid_amount_minor": 5000,
               "consumption_kind": "ordinary_consumption"}
    cid1, ev1 = _capture_with_evidence(
        conn, ctx, source, raw=_payment_raw([payment]))
    parse_evidence(conn, ctx, source=source, capture_id=cid1)

    # 第二份证据：列名变化（trade_no）＋新增列，response_hash 不同
    def parse_v11(raw_bytes, *, platform, account):
        from bookkeeper.services.parsers import ParseFailure
        payload = json.loads(raw_bytes.decode("utf-8"))
        from bookkeeper.domain.models import ParsedObservation, ParseResult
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
                    "merchant_order_no": None},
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
        changed = dict(payment)
        changed["trade_no"] = changed.pop("tx_id")
        changed["extra_column"] = "new-format-field"
        cid2, ev2 = _capture_with_evidence(
            conn, ctx, source, raw=_payment_raw([changed]),
            batch="b-s2", parser_version="mock-lingguang-payment-1.1")
        outcome = parse_evidence(conn, ctx, source=source, capture_id=cid2)
    finally:
        del PARSER_REGISTRY[("payment", "mock-lingguang-payment-1.1")]

    assert outcome.ok
    assert ev1 != ev2  # 两份证据均保存
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM parse_run").fetchone()["c"] == 2
    obs_id = conn.execute(
        "SELECT observation_id FROM observation").fetchone()[0]
    for run in conn.execute("SELECT result_payload FROM parse_run"):
        payload = json.loads(run["result_payload"])
        assert payload["observations"][0]["observation_id"] == obs_id


# ---------------- STRUCT-007：无稳定 ID 不静默合并 ----------------

def test_missing_stable_id_records_not_merged(conn, tmp_path):
    source = _payment_source()
    ctx = _ctx(tmp_path, source)
    rec = {"merchant": "便利店", "product": "饮料",
           "paid_at": "2026-12-10T10:00:00+08:00",
           "paid_amount_minor": 1500,
           "consumption_kind": "ordinary_consumption"}  # 无 tx_id
    cid, _ = _capture_with_evidence(
        conn, ctx, source, raw=_payment_raw([dict(rec), dict(rec)]))
    outcome = parse_evidence(conn, ctx, source=source, capture_id=cid)
    assert outcome.ok and outcome.parsed_count == 2

    rows = conn.execute(
        "SELECT * FROM observation ORDER BY rowid").fetchall()
    assert len(rows) == 2
    assert rows[0]["platform_record_id"] is None
    assert rows[1]["platform_record_id"] is None
    assert rows[0]["identity_key"] != rows[1]["identity_key"]
    assert rows[0]["raw_location"] != rows[1]["raw_location"]


# ---------------- STRUCT-008：已入账事项投影不被重写 ----------------

def test_posted_event_projection_frozen_on_replay(conn, tmp_path,
                                                  course_registry):
    # 直接注入（tests 专用夹具工厂）→ 跑批 → posted
    inject(conn, record_type="payment", platform="alipay", account="pay-1",
           record_id="tx-1",
           normalized={"merchant": "沃尔玛", "product": "超市采买",
                       "paid_at": "2026-12-10T10:00:00+08:00",
                       "paid_amount_minor": 5000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-post", course_registry)
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["status"] == "posted"
    before = conn.execute(
        "SELECT normalized_fields FROM observation").fetchone()[0]

    # 新解析：同一 tx-1 但商户字段不同
    source = _payment_source()
    ctx = _ctx(tmp_path, source)
    changed = {"tx_id": "tx-1", "merchant": "家乐福", "product": "超市采买",
               "paid_at": "2026-12-10T10:00:00+08:00",
               "paid_amount_minor": 5000,
               "consumption_kind": "ordinary_consumption"}
    cid, _ = _capture_with_evidence(
        conn, ctx, source, raw=_payment_raw([changed]))
    outcome = parse_evidence(conn, ctx, source=source, capture_id=cid)

    assert outcome.ok  # 解析本身成功，差异进入问题路径
    after = conn.execute(
        "SELECT normalized_fields FROM observation").fetchone()[0]
    assert after == before  # 已入账投影不被原地改写
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='parse_diff_posted_event'"
    ).fetchone()
    assert issue is not None
    assert issue["scope"] == f"event:{event['event_id']}"
    # 新解析完整快照留存在 parse_run
    run = conn.execute(
        "SELECT * FROM parse_run WHERE capture_id=?", (cid,)).fetchone()
    assert run["status"] == "succeeded"
    snap = json.loads(run["result_payload"])["observations"][0]
    assert snap["normalized_fields"]["merchant"] == "家乐福"
    # 重放不重复生成问题
    parse_evidence(conn, ctx, source=source, capture_id=cid)
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue"
        " WHERE issue_type='parse_diff_posted_event'").fetchone()["c"] == 1
