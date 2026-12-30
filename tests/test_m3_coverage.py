"""M3-D：账户级来源覆盖合同与定向补证清单（COV-001—008）。

对应 samples/coverage/coverage_samples.yaml。断言最终数据库状态：
合同行、版本与 superseded_at、补证问题与派生清单。
"""
from __future__ import annotations

import json

import pytest
from conftest import inject

from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.adapters.mock_taobao import MockTaobaoAdapter
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import run_batch
from bookkeeper.services.capture import (
    current_coverage,
    declaration_completeness,
    declare_coverage,
    register_gap,
)
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.interaction import (
    SUPPLEMENT_KINDS,
    derive_supplement_list,
    request_evidence_supplement,
)


def _contract(source_id, account_id, *, source_type="order",
              status="declared_complete", methods=None,
              coverage_start="2026-12-01"):
    return {"source_id": source_id, "account_id": account_id,
            "source_type": source_type, "account_owner": "test-user",
            "payment_methods_covered": methods or ["alipay"],
            "coverage_start": coverage_start,
            "coverage_status": status, "known_limitations": []}


# ---------------- COV-001：同平台两账户不互相覆盖 ----------------

def test_same_platform_accounts_not_shared(conn):
    declare_coverage(conn, declaration_id="decl-1", profile="course",
                     sources=[_contract("taobao", "acc-1")])
    assert current_coverage(conn, "taobao", "acc-1", "course") is not None
    assert current_coverage(conn, "taobao", "acc-2", "course") is None
    assert current_coverage(conn, "taobao", "acc-1", "personal") is None


def test_contract_update_keeps_versions(conn):
    declare_coverage(conn, declaration_id="decl-1", profile="course",
                     sources=[_contract("taobao", "acc-1")])
    declare_coverage(
        conn, declaration_id="decl-2", profile="course",
        sources=[_contract("taobao", "acc-1", status="partial")])
    rows = conn.execute(
        "SELECT * FROM source_coverage_contract WHERE source_id='taobao'"
        " AND account_id='acc-1' ORDER BY version").fetchall()
    assert len(rows) == 2
    assert rows[0]["superseded_at"] is not None      # 旧版本保留
    assert rows[1]["superseded_at"] is None
    current = current_coverage(conn, "taobao", "acc-1", "course")
    assert current["version"] == 2
    assert current["coverage_status"] == "partial"


# ---------------- COV-002：组合声明不写成单平台天然完整 ----------------

def test_declaration_group_summary_not_system_proof(conn):
    declare_coverage(
        conn, declaration_id="decl-pay", profile="course",
        sources=[
            _contract("alipay", "acc-1", source_type="payment",
                      methods=["alipay"]),
            _contract("wechat", "acc-1", source_type="payment",
                      methods=["wechat"]),
        ])
    summary = declaration_completeness(conn, "decl-pay")
    assert len(summary["members"]) == 2
    assert summary["all_declared_complete"] is True
    # 仅汇总用户声明事实，不输出系统自证的“全部覆盖”
    assert summary["semantics"] == "user_declaration_summary_not_system_proof"
    # 成员行各自独立，不存在“单平台天然完整”的全局结论
    only_alipay = current_coverage(conn, "alipay", "acc-1", "course")
    assert only_alipay["declaration_id"] == "decl-pay"
    assert current_coverage(conn, "wechat", "acc-1", "course") is not None


# ---------------- COV-003：支付完整≠所有支出来源完整 ----------------

def test_payment_complete_not_all_sources(conn):
    declare_coverage(conn, declaration_id="decl-1", profile="course",
                     sources=[_contract("alipay", "acc-1",
                                        source_type="payment")])
    assert current_coverage(conn, "taobao", "acc-1", "course") is None


# ---------------- COV-004：开放缺口生成准确区间补证 ----------------

def test_open_gap_generates_targeted_supplement(conn):
    declare_coverage(conn, declaration_id="decl-1", profile="course",
                     sources=[_contract("taobao", "acc-1")])
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-15", range_end="2026-12-18",
                 reason="auth_expired")
    items = derive_supplement_list(conn, "course")
    assert len(items) == 1
    item = items[0]
    assert item["kind"] == "coverage_gap"
    assert item["detail"]["range_start"] == "2026-12-15"
    assert item["detail"]["range_end"] == "2026-12-18"
    assert item["detail"]["reason"] == "auth_expired"
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?",
        (item["issue_id"],)).fetchone()
    assert issue["issue_type"] == "evidence_supplement"
    assert "2026-12-15" in issue["scope"]


def test_gap_without_contract_no_supplement(conn):
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-15", range_end="2026-12-18",
                 reason="query_failed")
    assert derive_supplement_list(conn, "course") == []


# ---------------- COV-005：重复生成幂等 ----------------

def test_supplement_generation_idempotent(conn):
    declare_coverage(conn, declaration_id="decl-1", profile="course",
                     sources=[_contract("taobao", "acc-1")])
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-15", range_end="2026-12-18",
                 reason="auth_expired")
    derive_supplement_list(conn, "course")
    derive_supplement_list(conn, "course")
    items = derive_supplement_list(conn, "course")
    assert len(items) == 1
    assert conn.execute(
        "SELECT COUNT(*) c FROM issue"
        " WHERE issue_type='evidence_supplement'").fetchone()["c"] == 1


# ---------------- COV-006：纯分类未知不自动要求截图 ----------------

def test_pure_classification_no_screenshot_request(conn, course_registry):
    inject(conn, record_type="payment", record_id="tx-c6",
           normalized={"merchant": "陌生商户", "product": "不明物品",
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-c6", course_registry)
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='classification'").fetchone()
    assert derive_supplement_list(conn, "course") == []
    # 明确指出缺证据时才可转换
    supplement_id = request_evidence_supplement(
        conn, issue_id=issue["issue_id"], needed_fields=["product"])
    items = derive_supplement_list(conn, "course")
    assert [i["kind"] for i in items] == ["evidence_supplement"]
    assert items[0]["issue_id"] == supplement_id


def test_non_classification_issue_rejected_for_supplement(conn):
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-15", range_end="2026-12-18",
                 reason="query_failed")
    with pytest.raises(ValueError, match="仅分类问题"):
        request_evidence_supplement(conn, issue_id="iss-nonexistent",
                                    needed_fields=["product"])


# ---------------- COV-007：无第五互动分区 ----------------

def test_supplements_use_existing_issue_machine(conn, course_registry):
    declare_coverage(conn, declaration_id="decl-1", profile="course",
                     sources=[_contract("taobao", "acc-1")])
    register_gap(conn, source_id="taobao", account_id="acc-1",
                 range_start="2026-12-15", range_end="2026-12-18",
                 reason="auth_expired")
    items = derive_supplement_list(conn, "course")
    assert SUPPLEMENT_KINDS == ("coverage_gap", "link_ambiguous",
                                "evidence_supplement", "parse_diff")
    valid_states = {"open", "pending", "answered", "resolved",
                    "deferred", "cancelled"}
    for item in items:
        assert item["kind"] in SUPPLEMENT_KINDS
        assert item["status"] in valid_states
    # 互动包为固定四分区（M4-A），无第五分区；补证复用 Issue 状态机
    from bookkeeper.services.batch import get_or_create_batch
    from bookkeeper.services.interaction import (
        SECTIONS,
        build_interaction_pack,
    )
    get_or_create_batch(conn, "b-cov7", "weekly")
    pack = build_interaction_pack(conn, batch_key="b-cov7",
                                  registry=course_registry)
    assert set(pack["sections"].keys()) == set(SECTIONS)
    assert len(SECTIONS) == 4


# ---------------- COV-008：来源异常只影响其覆盖范围 ----------------

def test_source_exception_scoped(conn, tmp_path, course_registry):
    taobao = SourceConfig(
        source_id="taobao", account_id="acc-1", source_type="order",
        adapter=MockTaobaoAdapter({"orders": [
            {"range": ["2026-12-01", "2026-12-22"],
             "fault": {"at": "auth_expired"}}]}),
        coverage_start="2026-12-01")
    alipay = SourceConfig(
        source_id="alipay", account_id="pay-1", source_type="payment",
        adapter=MockLingguangAdapter({"queries": [
            {"range": ["2026-12-01", "2026-12-22"],
             "answer": {"status": "ok", "declared_count": 1,
                        "source_total_minor": 5000,
                        "records": [{
                            "tx_id": "tx-1", "merchant": "沃尔玛",
                            "product": "超市采买",
                            "paid_at": "2026-12-10T10:00:00+08:00",
                            "paid_amount_minor": 5000,
                            "consumption_kind": "ordinary_consumption"}]}}]}),
        coverage_start="2026-12-01")
    ctx = RunContext(
        registry=course_registry,
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks", sources=[taobao, alipay])
    declare_coverage(conn, declaration_id="decl-1", profile="course",
                     sources=[_contract("taobao", "acc-1")])
    summary = run_batch(conn, "b-c8", course_registry, context=ctx,
                        collect_until="2026-12-22")

    # 支付宝事项照常入账
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["status"] == "posted"
    assert conn.execute(
        "SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 1
    # 淘宝缺口登记且生成定向补证；批次不整体失败
    assert summary["result"] == "completed_with_open_issues"
    gap = conn.execute("SELECT * FROM coverage_gap").fetchone()
    assert gap["source_id"] == "taobao"
    assert gap["reason"] == "auth_expired"
    items = derive_supplement_list(conn, "course")
    assert any(i["kind"] == "coverage_gap"
               and i["detail"]["source_id"] == "taobao" for i in items)
