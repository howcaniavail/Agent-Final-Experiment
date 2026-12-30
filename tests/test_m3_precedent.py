"""M3-C：规则与动态分类先例（PREC-001—009＋脏数据防御）。

对应 samples/precedent/precedent_samples.yaml 与 CLASS-INT-002。
断言最终数据库状态：classification_precedent 行、版本、状态、
hit_count、事项分类与问题。
"""
from __future__ import annotations

import json

from conftest import inject

from bookkeeper.services.batch import run_batch
from bookkeeper.services.interaction import answer_issue
from bookkeeper.services.rules import load_registry
from bookkeeper.config import Profile

MERCHANT = "陌生商户甲"
PRODUCT = "不明物品X"


def _blocked_classification(conn, registry, batch_key, *,
                            record_id, merchant=MERCHANT, product=PRODUCT):
    """注入一笔规则不命中的支付并跑批，返回 (event_id, issue_id)。"""
    inject(conn, record_type="payment", record_id=record_id,
           normalized={"merchant": merchant, "product": product,
                       "paid_at": "2026-12-20T10:00:00+08:00",
                       "paid_amount_minor": 3000,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, batch_key, registry)
    event = conn.execute(
        "SELECT * FROM economic_event WHERE status='blocked'"
        " ORDER BY rowid DESC").fetchone()
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='classification'"
        " AND scope=? AND status='pending'",
        (f"event:{event['event_id']}",)).fetchone()
    return event["event_id"], issue["issue_id"]


def _precedents(conn, where="1=1", params=()):
    return conn.execute(
        f"SELECT * FROM classification_precedent WHERE {where}",
        params).fetchall()


# ---------------- PREC-001：只确认本笔 → 单笔先例，无长期规则 ----------------

def test_single_answer_saves_single_event_precedent_only(
        conn, course_registry):
    rules_before = len(load_registry(Profile.COURSE).rules)
    event_id, issue_id = _blocked_classification(
        conn, course_registry, "b-p1", record_id="tx-p1")
    result = answer_issue(conn, course_registry, issue_id, category="CO-FOOD")
    assert result == "resolved"

    rows = _precedents(conn)
    assert len(rows) == 1
    row = rows[0]
    assert row["scope"] == "single_event"
    assert row["event_id"] == event_id
    assert row["context_json"] is None
    assert row["target_category_id"] == "CO-FOOD"
    assert row["source_issue_id"] == issue_id
    assert row["profile"] == "course"
    assert row["status"] == "active"
    # 注册表未被写入（长期规则不泛化）
    assert len(load_registry(Profile.COURSE).rules) == rules_before
    assert not _precedents(conn, "scope='scenario'")


# ---------------- PREC-002：场景先例保存与复用 ----------------

def test_scenario_precedent_reused_for_same_context(conn, course_registry):
    _event1, issue1 = _blocked_classification(
        conn, course_registry, "b-p2a", record_id="tx-p2a")
    answer_issue(conn, course_registry, issue1, category="CO-FOOD",
                 precedent_scope="scenario")
    assert _precedents(conn, "scope='scenario'")

    # 相同上下文新事项：直接按先例分类，不再提问
    inject(conn, record_type="payment", record_id="tx-p2b",
           normalized={"merchant": MERCHANT, "product": PRODUCT,
                       "paid_at": "2026-12-21T10:00:00+08:00",
                       "paid_amount_minor": 4200,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-p2b", course_registry)
    event2 = conn.execute(
        "SELECT * FROM economic_event ORDER BY rowid DESC").fetchone()
    assert event2["category_id"] == "CO-FOOD"
    assert event2["classification_status"] == "confirmed"
    assert event2["status"] == "posted"
    precedent = _precedents(conn, "scope='scenario'")[0]
    assert precedent["hit_count"] == 1
    # 不产生新的分类问题
    assert not conn.execute(
        "SELECT 1 FROM issue WHERE issue_type='classification'"
        " AND scope=?", (f"event:{event2['event_id']}",)).fetchone()


# ---------------- PREC-003：单笔先例优先于场景先例 ----------------

def test_single_event_precedent_beats_scenario(conn, course_registry):
    from bookkeeper.services.interaction import _save_precedent
    _event1, issue1 = _blocked_classification(
        conn, course_registry, "b-p3a", record_id="tx-p3a")
    answer_issue(conn, course_registry, issue1, category="CO-DAILY",
                 precedent_scope="scenario")

    inject(conn, record_type="payment", record_id="tx-p3b",
           normalized={"merchant": MERCHANT, "product": PRODUCT,
                       "paid_at": "2026-12-21T10:00:00+08:00",
                       "paid_amount_minor": 4200,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-p3b", course_registry)
    event2 = conn.execute(
        "SELECT * FROM economic_event ORDER BY rowid DESC").fetchone()
    assert event2["category_id"] == "CO-DAILY"  # 场景先例生效

    # 同事项另存不同目标的单笔先例 → 重评应采用单笔
    _save_precedent(conn, course_registry, event=event2, target="CO-FOOD",
                    scope="single_event", source_issue_id=issue1,
                    source_answer_version=1)
    conn.execute(
        "UPDATE economic_event SET category_id=NULL,"
        " classification_status='unclassified', status='evaluating'"
        " WHERE event_id=?", (event2["event_id"],))
    from bookkeeper.services.interaction import re_evaluate_event
    assert re_evaluate_event(conn, course_registry,
                             event2["event_id"]) == "ready"
    event2 = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (event2["event_id"],)).fetchone()
    assert event2["category_id"] == "CO-FOOD"


# ---------------- PREC-004：多条同目标先例全部记录 ----------------

def test_multiple_same_target_precedents_all_recorded(
        conn, course_registry):
    _event1, issue1 = _blocked_classification(
        conn, course_registry, "b-p4a", record_id="tx-p4a")
    answer_issue(conn, course_registry, issue1, category="CO-FOOD",
                 precedent_scope="scenario")
    # 第二条同目标、不同条件子集的场景先例（直接登记，模拟历史积累）
    conn.execute(
        "INSERT INTO classification_precedent (precedent_id, profile,"
        " scope, event_id, context_json, context_fingerprint,"
        " target_category_id, source_issue_id, source_answer_version,"
        " confirmed_at, effective_start, version, status, hit_count,"
        " created_at, updated_at)"
        " VALUES ('pre-manual-1','course','scenario',NULL,"
        " ?, 'fp-manual-1','CO-FOOD',?,1,'2026-12-21','2026-12-21',1,"
        " 'active',0,'2026-12-21T00:00:00+08:00','2026-12-21T00:00:00+08:00')",
        (json.dumps({"merchant": MERCHANT}, ensure_ascii=False), issue1))

    inject(conn, record_type="payment", record_id="tx-p4b",
           normalized={"merchant": MERCHANT, "product": PRODUCT,
                       "paid_at": "2026-12-21T10:00:00+08:00",
                       "paid_amount_minor": 4200,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-p4b", course_registry)
    event2 = conn.execute(
        "SELECT * FROM economic_event ORDER BY rowid DESC").fetchone()
    assert event2["category_id"] == "CO-FOOD"
    hits = conn.execute(
        "SELECT precedent_id, hit_count FROM classification_precedent"
        " WHERE scope='scenario' ORDER BY precedent_id").fetchall()
    assert all(h["hit_count"] == 1 for h in hits)
    audit = conn.execute(
        "SELECT decision FROM audit_record WHERE action='classify'"
        " AND event_id=?", (event2["event_id"],)).fetchone()
    ids = json.loads(audit["decision"])["precedent_ids"]
    assert len(ids) == 2


# ---------------- PREC-005：不同目标冲突不任选 ----------------

def _insert_conflicting_precedent(conn, issue_id, target, context):
    conn.execute(
        "INSERT INTO classification_precedent (precedent_id, profile,"
        " scope, event_id, context_json, context_fingerprint,"
        " target_category_id, source_issue_id, source_answer_version,"
        " confirmed_at, effective_start, version, status, hit_count,"
        " created_at, updated_at)"
        " VALUES ('pre-conflict-1','course','scenario',NULL,"
        " ?, 'fp-conflict-1',?,?,1,'2026-12-21','2026-12-21',1,"
        " 'active',0,'2026-12-21T00:00:00+08:00','2026-12-21T00:00:00+08:00')",
        (json.dumps(context, ensure_ascii=False), target, issue_id))


def _setup_conflict(conn, course_registry):
    """搭建两条不同目标场景先例的冲突，返回 (event_id, issue_id)。"""
    _event1, issue1 = _blocked_classification(
        conn, course_registry, "b-p5a", record_id="tx-p5a")
    answer_issue(conn, course_registry, issue1, category="CO-FOOD",
                 precedent_scope="scenario")
    _insert_conflicting_precedent(conn, issue1, "CO-DAILY",
                                  {"merchant": MERCHANT})
    inject(conn, record_type="payment", record_id="tx-p5b",
           normalized={"merchant": MERCHANT, "product": PRODUCT,
                       "paid_at": "2026-12-21T10:00:00+08:00",
                       "paid_amount_minor": 4200,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-p5b", course_registry)
    event2 = conn.execute(
        "SELECT * FROM economic_event ORDER BY rowid DESC").fetchone()
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='precedent_conflict'"
        " AND scope=?", (f"event:{event2['event_id']}",)).fetchone()
    return event2, issue


def test_conflicting_precedents_block_without_pick(conn, course_registry):
    event2, issue = _setup_conflict(conn, course_registry)
    assert event2["category_id"] is None
    assert event2["status"] == "blocked"
    assert issue is not None
    # 无任何一方被采用
    assert all(p["hit_count"] == 0
               for p in _precedents(conn, "scope='scenario'"))


# ---------------- PREC-006：冲突解决保留版本，不静默覆盖 ----------------

def test_conflict_resolution_preserves_versions(conn, course_registry):
    _event2, issue = _setup_conflict(conn, course_registry)
    issue_id = issue["issue_id"]
    # 投递后回答（新批次重提，M4-A 投递接口）
    from bookkeeper.services.batch import get_or_create_batch
    from bookkeeper.services.interaction import deliver_interaction_pack
    get_or_create_batch(conn, "b-p6c", "weekly")
    deliver_interaction_pack(conn, batch_key="b-p6c",
                             registry=course_registry)
    result = answer_issue(conn, course_registry, issue_id,
                          category="CO-FOOD", precedent_scope="scenario",
                          batch_key="b-p6c")
    assert result == "resolved"

    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_id=?", (issue_id,)).fetchone()
    resolution = json.loads(issue["resolution"])
    assert resolution["ruling"] == "user_ruled"
    assert "pre-conflict-1" in resolution["conflicting_precedent_ids"]
    assert "pre-conflict-1" in resolution["retired_precedent_ids"]

    # 被否决先例：行与版本保留，显式退役
    loser = conn.execute(
        "SELECT * FROM classification_precedent"
        " WHERE precedent_id='pre-conflict-1'").fetchone()
    assert loser["status"] == "retired"
    assert loser["effective_end"] is not None
    # 新先例保存且版本递增
    winner = conn.execute(
        "SELECT * FROM classification_precedent WHERE status='active'"
        " AND scope='scenario' AND target_category_id='CO-FOOD'"
        " ORDER BY version DESC").fetchone()
    assert winner["version"] >= 2
    # 全部先例行仍在（无物理删除/覆盖）
    assert conn.execute(
        "SELECT COUNT(*) c FROM classification_precedent"
        " WHERE scope='scenario'").fetchone()["c"] == 3


# ---------------- PREC-007：双配置隔离 ----------------

def test_precedent_profile_isolation(conn, personal_registry,
                                     course_registry):
    _event1, issue1 = _blocked_classification(
        conn, personal_registry, "b-p7a", record_id="tx-p7a")
    answer_issue(conn, personal_registry, issue1,
                 category="PE-FOOD", precedent_scope="scenario")
    row = _precedents(conn)[0]
    assert row["profile"] == "personal"

    inject(conn, record_type="payment", record_id="tx-p7b",
           normalized={"merchant": MERCHANT, "product": PRODUCT,
                       "paid_at": "2026-12-21T10:00:00+08:00",
                       "paid_amount_minor": 4200,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-p7b", course_registry)
    event2 = conn.execute(
        "SELECT * FROM economic_event ORDER BY rowid DESC").fetchone()
    assert event2["category_id"] is None  # course 不命中 personal 先例
    assert event2["status"] == "blocked"
    assert _precedents(conn)[0]["hit_count"] == 0


# ---------------- PREC-008：未确认判断不成为先例 ----------------

def test_unconfirmed_judgment_not_precedent(conn, course_registry):
    _blocked_classification(conn, course_registry, "b-p8", record_id="tx-p8")
    assert not _precedents(conn)
    # 重放批次也不产生先例
    run_batch(conn, "b-p8", course_registry)
    assert not _precedents(conn)


# ---------------- PREC-009：非法类目拒绝保存与使用 ----------------

def test_invalid_category_rejected_on_save(conn, course_registry):
    _event, issue_id = _blocked_classification(
        conn, course_registry, "b-p9", record_id="tx-p9")
    result = answer_issue(conn, course_registry, issue_id,
                          category="CO-NONEXISTENT")
    assert result == "reopened"
    assert not _precedents(conn)


def test_invalid_category_precedent_not_used(conn, course_registry):
    _event1, issue1 = _blocked_classification(
        conn, course_registry, "b-p9b", record_id="tx-p9a")
    _insert_conflicting_precedent(conn, issue1, "CO-NONEXISTENT",
                                  {"merchant": MERCHANT})
    inject(conn, record_type="payment", record_id="tx-p9b",
           normalized={"merchant": MERCHANT, "product": PRODUCT,
                       "paid_at": "2026-12-21T10:00:00+08:00",
                       "paid_amount_minor": 4200,
                       "consumption_kind": "ordinary_consumption"})
    run_batch(conn, "b-p9c", course_registry)
    event2 = conn.execute(
        "SELECT * FROM economic_event ORDER BY rowid DESC").fetchone()
    assert event2["category_id"] != "CO-NONEXISTENT"
    rejected = conn.execute(
        "SELECT COUNT(*) c FROM audit_record"
        " WHERE action='precedent'"
        " AND result='invalid_category_rejected'").fetchone()["c"]
    assert rejected >= 1


# ---------------- 脏数据防御：多条有效单笔先例进冲突（0.10） ----------------

def test_multiple_active_single_precedents_conflict(conn, course_registry):
    _event1, issue1 = _blocked_classification(
        conn, course_registry, "b-p10a", record_id="tx-p10a")
    answer_issue(conn, course_registry, issue1, category="CO-FOOD")
    # 模拟索引建立前的历史脏数据：临时移除部分唯一索引
    conn.execute("DROP INDEX idx_precedent_single_active")
    event_id = _precedents(conn)[0]["event_id"]
    conn.execute(
        "INSERT INTO classification_precedent (precedent_id, profile,"
        " scope, event_id, target_category_id, source_issue_id,"
        " source_answer_version, confirmed_at, effective_start, version,"
        " status, hit_count, created_at, updated_at)"
        " VALUES ('pre-dirty-1','course','single_event',?,'CO-DAILY',?,1,"
        " '2026-12-21','2026-12-21',2,'active',0,"
        " '2026-12-21T00:00:00+08:00','2026-12-21T00:00:00+08:00')",
        (event_id, issue1))
    # 脏数据存在时索引无法重建；测试库随用例销毁，保留移除状态
    conn.execute(
        "UPDATE economic_event SET category_id=NULL,"
        " classification_status='unclassified', status='evaluating'"
        " WHERE event_id=?", (event_id,))
    from bookkeeper.services.interaction import re_evaluate_event
    outcome = re_evaluate_event(conn, course_registry, event_id)
    assert outcome == "blocked"
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='precedent_conflict'"
        " AND scope=?", (f"event:{event_id}",)).fetchone()
    assert issue is not None
    event = conn.execute(
        "SELECT category_id FROM economic_event WHERE event_id=?",
        (event_id,)).fetchone()
    assert event["category_id"] is None
