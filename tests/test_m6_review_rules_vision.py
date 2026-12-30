"""M6 综合审查整改 R2：视觉提交、真实来源、规则与先例。"""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.capture import declare_coverage, get_or_create_capture
from bookkeeper.services.classify import classify_events
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.interaction import _try_precedents, answer_issue
from bookkeeper.services.reconcile import process_observations
from bookkeeper.services.rules import match_rule, with_imported_rules
from bookkeeper.services.structuring import parse_evidence
from bookkeeper.services.vision import (
    BusinessReject,
    ingest_image,
    promote_visual_attempt,
    resolve_event_source_scope,
    supplement_event,
)
from conftest import inject
from test_m6_precedent import _confirm, _stage_precedent
from test_m6_vertical import _activate_course_rule


FIXTURES = Path(__file__).resolve().parents[1] / "samples" / "vision" / "fixtures"


def _coverage(conn, name, *, source_id="alipay", account="acc-1", profile="course"):
    declare_coverage(
        conn, declaration_id=f"coverage-{name}-{profile}", profile=profile,
        sources=[{
            "source_id": source_id, "account_id": account,
            "source_type": "payment", "account_owner": "测试人",
            "payment_methods_covered": ["mock"],
            "coverage_start": "2020-01-01", "coverage_status": "declared_complete",
        }])


def _real_observation(conn, tmp_path, registry, name, *, source_id="alipay",
                      account="acc-1", profile="course", contract=True,
                      paid_at="2026-06-15T10:00:00+08:00", amount=1234,
                      merchant="真实来源商户", product="图书"):
    if contract and profile is not None:
        _coverage(conn, name, source_id=source_id, account=account, profile=profile)
    source = SourceConfig(
        source_id=source_id, account_id=account, source_type="payment",
        adapter=object(), coverage_start="2020-01-01")
    ctx = RunContext(
        registry=registry, evidence_store=EvidenceStore(tmp_path / "real-evidence"),
        lock_dir=tmp_path / "locks", sources=[source])
    batch_key = f"real-{name}"
    get_or_create_batch(conn, batch_key, "weekly", paid_at[:7])
    capture_id, _ = get_or_create_capture(
        conn, batch_key=batch_key, source_id=source_id, account_id=account,
        range_start="2020-01-01", range_end="2030-12-31",
        capture_purpose="scheduled", parser_version="mock-lingguang-payment-1.0")
    raw = json.dumps({
        "range": ["2020-01-01", "2030-12-31"], "declared_count": 1,
        "source_total_minor": None, "empty_declared": False, "warnings": [],
        "records": [{
            "tx_id": f"tx-{name}", "merchant": merchant, "product": product,
            "paid_at": paid_at, "paid_amount_minor": amount,
            "consumption_kind": "ordinary_consumption",
        }],
    }, ensure_ascii=False).encode()
    evidence_id = ctx.evidence_store.save(
        conn, capture_id=capture_id, source_id=source_id, account_id=account,
        batch_key=batch_key, range_start="2020-01-01", range_end="2030-12-31",
        parser_version="mock-lingguang-payment-1.0", raw_bytes=raw)
    conn.execute("UPDATE capture_record SET evidence_id=? WHERE capture_id=?",
                 (evidence_id, capture_id))
    outcome = parse_evidence(conn, ctx, source=source, capture_id=capture_id)
    assert outcome.ok and outcome.parsed_count == 1
    return conn.execute(
        "SELECT * FROM observation WHERE capture_id=?", (capture_id,)).fetchone()


def _real_event(conn, tmp_path, registry, name, **kwargs):
    observation = _real_observation(conn, tmp_path, registry, name, **kwargs)
    event_id = process_observations(
        conn, observation_ids=[observation["observation_id"]])[0]
    return event_id, observation


def _visual(conn, tmp_path, *, source_id="alipay", platform="alipay",
            account="acc-1", profile="course", fields=None, confidence=None):
    candidate_fields = {
        "merchant": "真实来源商户", "product": "图书",
        "paid_at": "2026-06-15T10:00:00+08:00", "paid_amount_minor": 1234,
        "platform_record_id": "visual-real-ext",
        "consumption_kind": "ordinary_consumption",
    }
    candidate_fields.update(fields or {})
    local = {"fields": candidate_fields}
    if confidence is not None:
        local["field_confidence"] = confidence
    return ingest_image(
        conn, EvidenceStore(tmp_path / "visual-evidence"),
        raw_bytes=(FIXTURES / "fixed.png").read_bytes(), source_id=source_id,
        platform=platform, account_id=account, profile=profile,
        storage_period="2026-06", ext="png",
        input_manifest={"local_candidate": local})


def _attempt_id(candidate):
    return candidate["attempt"]["attempt_id"]


def _changes(conn):
    return conn.total_changes


@pytest.mark.parametrize("outcome", ["promoted", "conflict"])
def test_visual_b_replay_requires_path_profile_and_target(
        conn, tmp_path, course_registry, outcome):
    amount = 1234 if outcome == "promoted" else 9999
    event_id, observation = _real_event(
        conn, tmp_path, course_registry, f"b-replay-{outcome}", amount=amount)
    evidence_source = conn.execute(
        "SELECT source_id FROM evidence WHERE evidence_id=?",
        (observation["evidence_ref"],)).fetchone()[0]
    candidate = _visual(conn, tmp_path, source_id=evidence_source)
    first = supplement_event(
        conn, course_registry, attempt_id=_attempt_id(candidate),
        target_event_id=event_id)
    assert first["status"] == ("posted" if outcome == "promoted" else "conflict")
    assert first["path"] == "B"
    assert first["target_event_id"] == event_id
    assert first["profile"] == "course"
    before = _changes(conn)

    replay = supplement_event(
        conn, course_registry, attempt_id=_attempt_id(candidate),
        target_event_id=event_id)
    assert replay["status"] == "reused"
    assert _changes(conn) == before

    saved = conn.execute(
        "SELECT commit_refs FROM visual_attempt WHERE attempt_id=?",
        (_attempt_id(candidate),)).fetchone()
    legacy = json.loads(saved["commit_refs"])
    legacy.pop("path")
    conn.execute("UPDATE visual_attempt SET commit_refs=? WHERE attempt_id=?",
                 (json.dumps(legacy), _attempt_id(candidate)))
    before = _changes(conn)
    with pytest.raises(BusinessReject):
        supplement_event(
            conn, course_registry, attempt_id=_attempt_id(candidate),
            target_event_id=event_id)
    assert _changes(conn) == before


@pytest.mark.parametrize("first_path", ["A", "B-ok", "B-conflict"])
def test_visual_a_and_b_are_mutually_exclusive_without_writes(
        conn, tmp_path, course_registry, first_path):
    amount = 9999 if first_path == "B-conflict" else 1234
    event_id, observation = _real_event(
        conn, tmp_path, course_registry, f"mutex-{first_path}", amount=amount)
    candidate = _visual(conn, tmp_path)
    attempt_id = _attempt_id(candidate)
    if first_path == "A":
        promote_visual_attempt(
            conn, course_registry, attempt_id=attempt_id,
            confirm_personal_consumption=True)
    else:
        supplement_event(
            conn, course_registry, attempt_id=attempt_id,
            target_event_id=event_id)
    before = _changes(conn)

    with pytest.raises(BusinessReject):
        if first_path == "A":
            supplement_event(
                conn, course_registry, attempt_id=attempt_id,
                target_event_id=event_id)
        else:
            promote_visual_attempt(
                conn, course_registry, attempt_id=attempt_id,
                confirm_personal_consumption=True)
    assert _changes(conn) == before


def test_visual_a_same_path_replay_still_reuses(conn, tmp_path, course_registry):
    candidate = _visual(conn, tmp_path)
    first = promote_visual_attempt(
        conn, course_registry, attempt_id=_attempt_id(candidate),
        confirm_personal_consumption=True)
    assert first["path"] == "A"
    assert first["target_event_id"] is None
    assert first["profile"] == "course"
    before = _changes(conn)
    replay = promote_visual_attempt(
        conn, course_registry, attempt_id=_attempt_id(candidate),
        confirm_personal_consumption=True)
    assert replay["status"] == "reused"
    assert _changes(conn) == before


@pytest.mark.parametrize("entry", ["A", "B"])
def test_visual_commit_rejects_asset_profile_mismatch_before_any_write(
        conn, tmp_path, course_registry, entry):
    event_id, _ = _real_event(conn, tmp_path, course_registry, f"profile-{entry}")
    candidate = _visual(conn, tmp_path, profile="personal")
    before = _changes(conn)
    with pytest.raises(BusinessReject):
        if entry == "A":
            promote_visual_attempt(
                conn, course_registry, attempt_id=_attempt_id(candidate),
                confirm_personal_consumption=True)
        else:
            supplement_event(
                conn, course_registry, attempt_id=_attempt_id(candidate),
                target_event_id=event_id)
    assert _changes(conn) == before


def test_source_scope_uses_real_observation_evidence_and_active_contract(
        conn, tmp_path, course_registry):
    event_id, observation = _real_event(
        conn, tmp_path, course_registry, "resolver-real")
    normalized = json.loads(observation["normalized_fields"])
    assert not any(key.startswith("_source_") for key in normalized)
    # 同 profile 的历史版本被 supersede 后，不造成多 profile／多版本歧义。
    _coverage(conn, "resolver-real-v2")

    assert resolve_event_source_scope(conn, event_id) == {
        "profile": "course", "source_id": "alipay",
        "platform": "alipay", "account_id": "acc-1"}


def test_source_scope_rejects_ambiguous_profiles_and_inconsistent_annotations(
        conn, tmp_path, course_registry):
    event_id, observation = _real_event(
        conn, tmp_path, course_registry, "resolver-ambiguous")
    _coverage(conn, "resolver-ambiguous", profile="personal")
    assert resolve_event_source_scope(conn, event_id) is None

    normalized = json.loads(observation["normalized_fields"])
    normalized.update({"_source_profile": "course", "_source_account": "other"})
    conn.execute("UPDATE observation SET normalized_fields=? WHERE observation_id=?",
                 (json.dumps(normalized, ensure_ascii=False),
                  observation["observation_id"]))
    assert resolve_event_source_scope(conn, event_id) is None


def test_markdown_source_annotations_follow_inline_platform_and_account(
        conn, tmp_path, course_registry):
    from bookkeeper.config import Profile
    from bookkeeper.services.initialization import commit_import
    from bookkeeper.services.md_import import preview_import, stage_markdown

    path = tmp_path / "inline-source.md"
    path.write_text("""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-06-15 | 行内来源商户 | 12.34 | CO-EDUCATION | expense | alipay | row-account | inline-source-ext |
""", encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "markdown-source-evidence"), path,
        source_id="history-inline", platform="document-platform",
        account_id="document-account", profile="course", storage_period="2026-06")
    record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record_id])
    committed = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[record_id], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    observation = conn.execute(
        "SELECT o.*,d.source_id FROM observation o JOIN import_document d"
        " ON d.evidence_id=o.evidence_ref WHERE o.observation_id=?",
        (committed["results"][0]["observation_id"],)).fetchone()
    normalized = json.loads(observation["normalized_fields"])
    assert observation["platform"] == "alipay"
    assert observation["account"] == "row-account"
    assert normalized["_source_platform"] == observation["platform"]
    assert normalized["_source_account"] == observation["account"]
    assert normalized["_source_id"] == observation["source_id"] == "history-inline"


def test_real_source_supports_visual_b_and_single_event_precedent(
        conn, tmp_path, course_registry):
    event_id, observation = _real_event(
        conn, tmp_path, course_registry, "real-integration")
    evidence_source = conn.execute(
        "SELECT source_id FROM evidence WHERE evidence_id=?",
        (observation["evidence_ref"],)).fetchone()[0]
    candidate = _visual(conn, tmp_path, source_id=evidence_source)

    supplemented = supplement_event(
        conn, course_registry, attempt_id=_attempt_id(candidate),
        target_event_id=event_id)
    assert supplemented["event_id"] == event_id
    diagnostics = (
        dict(conn.execute("SELECT * FROM economic_event WHERE event_id=?",
                          (event_id,)).fetchone()),
        [dict(row) for row in conn.execute(
            "SELECT issue_type,status,resolution FROM issue WHERE scope=?",
            (f"event:{event_id}",))],
    )
    assert supplemented["status"] == "posted", diagnostics

    _, record_id, preview_hash = _stage_precedent(conn, tmp_path, "real-single")
    confirmed = _confirm(
        conn, course_registry, record_id, preview_hash, scope="single_event",
        event_id=event_id, context=None, origin_period=None)
    assert confirmed["status"] == "active"


@pytest.mark.parametrize("scope", ["profile", "source", "account"])
def test_visual_b_rejects_real_cross_scope_without_writes(
        conn, tmp_path, course_registry, scope):
    kwargs = {"profile": "personal"} if scope == "profile" else {}
    if scope == "source":
        kwargs["source_id"] = "other-source"
    if scope == "account":
        kwargs["account"] = "other-account"
    event_id, _ = _real_event(
        conn, tmp_path, course_registry, f"cross-{scope}", **kwargs)
    candidate = _visual(conn, tmp_path)
    before = _changes(conn)
    with pytest.raises(BusinessReject, match="visual_target_scope_mismatch"):
        supplement_event(
            conn, course_registry, attempt_id=_attempt_id(candidate),
            target_event_id=event_id)
    assert _changes(conn) == before


def _imported_rule(**overrides):
    rule = {
        "rule_id": "R2-IMPORTED", "rule_type": "classification",
        "product_conditions": [], "merchant_conditions": [],
        "remark_conditions": [], "target_category": "CO-DAILY",
        "priority": 1000, "effective_start": "2026-01-01",
        "effective_end": "2026-12-31", "platform_scope": None,
        "_imported": True,
    }
    rule.update(overrides)
    return rule


@pytest.mark.parametrize("field,conditions,cross_field", [
    ("product", "product_conditions", "merchant"),
    ("merchant", "merchant_conditions", "product"),
    ("remark", "remark_conditions", "merchant"),
])
def test_imported_conditions_are_isolated_by_normalized_field(
        course_registry, field, conditions, cross_field):
    registry = replace(course_registry, rules=[_imported_rule(**{conditions: ["ZZZ咖啡"]})])
    positive = {"product": "文具", "merchant": "文具店", "remark": "普通"}
    positive[field] = "ZZZ咖啡豆饼干" if field != "remark" else "ZZZ咖啡备注"
    assert match_rule(registry, positive, as_of_date="2026-06-01") is not None
    negative = {"product": "文具", "merchant": "文具店", "remark": "普通"}
    negative[cross_field] = "ZZZ咖啡豆饼干"
    assert match_rule(registry, negative, as_of_date="2026-06-01") is None


def test_imported_condition_groups_and_keyword_or_and_platform_list(course_registry):
    registry = replace(course_registry, rules=[_imported_rule(
        product_conditions=["ZZZ咖啡豆", "茶叶"],
        merchant_conditions=["ZZZ咖啡", "书店"], remark_conditions=["会员", "折扣"],
        platform_scope=["alipay", "wechat"])])
    base = {"product": "ZZZ咖啡豆饼干", "merchant": "ZZZ咖啡",
            "remark": "会员", "platform": "alipay"}
    assert match_rule(registry, base, as_of_date="2026-06-01") is not None
    assert match_rule(registry, dict(base, platform="taobao"),
                      as_of_date="2026-06-01") is None
    assert match_rule(registry, base, as_of_date="2025-12-31") is None
    assert match_rule(registry, base, as_of_date="2027-01-01") is None
    for field in ("product", "merchant", "remark"):
        assert match_rule(registry, dict(base, **{field: "文具"}),
                          as_of_date="2026-06-01") is None
    assert match_rule(registry, dict(base, product="茶叶", merchant="书店", remark="折扣"),
                      as_of_date="2026-06-01") is not None


def test_non_imported_rule_keeps_legacy_combined_text_or_semantics(course_registry):
    rule = _imported_rule(product_conditions=["不存在商品"],
                          merchant_conditions=["ZZZ咖啡"], _imported=False)
    registry = replace(course_registry, rules=[rule])
    assert match_rule(registry, {"product": "ZZZ咖啡豆饼干", "merchant": "文具店"}) \
        is not None


def test_visual_proposal_ignores_unknown_candidates_and_maps_confidence(
        conn, tmp_path, course_registry):
    event_id, _ = _real_event(
        conn, tmp_path, course_registry, "proposal-unknown", merchant="unknown",
        product="unknown")
    candidate = _visual(conn, tmp_path, fields={
        "merchant": "unknown", "product": "", "paid_amount_minor": 1234,
    }, confidence={"paid_amount_minor": 0.91, "paid_at": 0.82,
                   "merchant": 0.73, "product": 0.64})
    result = supplement_event(
        conn, course_registry, attempt_id=_attempt_id(candidate),
        target_event_id=event_id)
    items = {item["field"]: item for item in result["proposal"]}
    assert items["merchant"]["candidate"] == "unknown"
    assert not items["merchant"]["adopted"]
    assert "conflict" not in result["status"]
    assert items["amount_minor"]["confidence"] == 0.91
    assert items["business_time"]["confidence"] == 0.82
    assert items["merchant"]["confidence"] == 0.73
    assert items["product"]["confidence"] == 0.64
    assert all(0 <= item["confidence"] <= 1 for item in result["proposal"])


def test_visual_proposal_checks_all_original_observations(
        conn, tmp_path, course_registry):
    event_id, first = _real_event(
        conn, tmp_path, course_registry, "proposal-first", merchant="真实来源商户")
    second = _real_observation(
        conn, tmp_path, course_registry, "proposal-second", merchant="另一个商户")
    conn.execute("INSERT INTO event_observation (event_id,observation_id) VALUES (?,?)",
                 (event_id, second["observation_id"]))
    candidate = _visual(conn, tmp_path)
    result = supplement_event(
        conn, course_registry, attempt_id=_attempt_id(candidate),
        target_event_id=event_id)
    assert result["status"] == "conflict"
    merchant = next(item for item in result["proposal"] if item["field"] == "merchant")
    assert set(merchant["original_evidence_ids"]) == {
        first["evidence_ref"], second["evidence_ref"]}
    assert len(merchant["original_evidence_ids"]) == 2


@pytest.mark.parametrize("start,end", [
    ("20260101", "2026-12-31"), ("2026-W01-1", "2026-12-31"),
    ("2026-01-01", "2026-W52-5"), ("2026-12-31", "2026-01-01"),
])
def test_imported_precedent_rejects_non_calendar_or_reversed_dates_without_writes(
        conn, tmp_path, course_registry, start, end):
    _, record_id, preview_hash = _stage_precedent(
        conn, tmp_path, f"bad-date-{start}-{end}")
    before = _changes(conn)
    with pytest.raises(ValueError):
        _confirm(conn, course_registry, record_id, preview_hash,
                 effective_start=start, effective_end=end)
    assert _changes(conn) == before
    assert conn.execute("SELECT COUNT(*) FROM classification_precedent").fetchone()[0] == 0


@pytest.mark.parametrize("context", [
    {"merchant": "unknown", "platform": "alipay"},
    {"merchant": " unknown ", "platform": "alipay"},
    {"merchant": "合法商户", "product": ["unknown"]},
])
def test_scenario_context_recursively_rejects_unknown(
        conn, tmp_path, course_registry, context):
    _, record_id, preview_hash = _stage_precedent(
        conn, tmp_path, "unknown-context")
    before = _changes(conn)
    with pytest.raises(ValueError):
        _confirm(conn, course_registry, record_id, preview_hash, context=context)
    assert _changes(conn) == before


@pytest.mark.parametrize("start,end,expected", [
    ("2026-07-01", None, "none"),
    ("2026-01-01", "2026-06-14", "none"),
    ("2026-06-01", "2026-06-15", "classified"),
])
def test_imported_precedent_uses_event_business_date_window(
        conn, tmp_path, course_registry, start, end, expected):
    event_id, _ = _real_event(
        conn, tmp_path, course_registry, f"window-{start}-{end}",
        merchant=f"窗口商户{start}{end}")
    _, record_id, preview_hash = _stage_precedent(
        conn, tmp_path, f"window-{start}-{end}", merchant=f"窗口商户{start}{end}")
    created = _confirm(
        conn, course_registry, record_id, preview_hash,
        context={"merchant": f"窗口商户{start}{end}", "platform": "alipay"},
        effective_start=start, effective_end=end)
    assert created["status"] == "active"
    event = conn.execute("SELECT * FROM economic_event WHERE event_id=?",
                         (event_id,)).fetchone()
    assert _try_precedents(conn, course_registry, event) == expected


def _pending_amount_issue(conn, registry, name, *, batch=None):
    observation_id = inject(conn, record_id=f"answer-{name}", normalized={
        "merchant": f"回答商户{name}", "product": "教材",
        "paid_at": "2026-06-15T10:00:00+08:00", "paid_amount_minor": None,
        "consumption_kind": "ordinary_consumption"})
    event_id = process_observations(conn, observation_ids=[observation_id])[0]
    classify_events(conn, registry, event_ids=[event_id])
    issue = conn.execute(
        "SELECT * FROM issue WHERE scope=? AND issue_type='amount_unknown'",
        (f"event:{event_id}",)).fetchone()
    if batch is None:
        conn.execute("UPDATE issue SET status='pending' WHERE issue_id=?",
                     (issue["issue_id"],))
    else:
        from bookkeeper.services.interaction import deliver_interaction_pack
        get_or_create_batch(conn, batch, "weekly", "2026-06")
        deliver_interaction_pack(conn, batch_key=batch, registry=registry)
    return issue["issue_id"], event_id


def _freeze_empty_manifest(conn, registry, batch):
    from bookkeeper.services.rules import current_imported_ruleset_manifest
    manifest = current_imported_ruleset_manifest(conn, registry)
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch,)).fetchone()[0])
    checkpoint["imported_ruleset_manifest"] = manifest
    conn.execute("UPDATE batch SET checkpoint=? WHERE batch_key=?",
                 (json.dumps(checkpoint), batch))
    return manifest


@pytest.mark.parametrize("entry", ["service", "cli"])
def test_batch_answer_uses_frozen_empty_ruleset_after_new_activation(
        conn, tmp_path, course_registry, entry):
    batch = f"answer-freeze-{entry}"
    issue_id, event_id = _pending_amount_issue(
        conn, course_registry, entry, batch=batch)
    frozen = _freeze_empty_manifest(conn, course_registry, batch)
    _activate_course_rule(
        conn, tmp_path, course_registry, f"answer-new-{entry}",
        merchant=f"回答商户{entry}", target="CO-DAILY")

    if entry == "service":
        assert answer_issue(conn, course_registry, issue_id, amount_minor=1234) == "resolved"
    else:
        from bookkeeper.cli.main import issues_answer
        from bookkeeper.config import Profile
        db = Path(conn.execute("PRAGMA database_list").fetchone()[2])
        issues_answer(issue_id, category=None, kind=None, amount=1234,
                      batch_key=None, profile=Profile.COURSE, db=db)
    event = conn.execute("SELECT * FROM economic_event WHERE event_id=?",
                         (event_id,)).fetchone()
    assert event["category_id"] != "CO-DAILY"
    contexts = conn.execute(
        "SELECT decision FROM audit_record WHERE action='answer_issue'"
        " AND result='ruleset_context' AND issue_id=?", (issue_id,)).fetchall()
    assert json.loads(contexts[-1][0])["ruleset_hash"] == frozen["ruleset_hash"]


def test_non_batch_answer_uses_and_audits_current_ruleset(
        conn, tmp_path, course_registry):
    issue_id, event_id = _pending_amount_issue(conn, course_registry, "current")
    activated = _activate_course_rule(
        conn, tmp_path, course_registry, "answer-current",
        merchant="回答商户current", target="CO-DAILY")
    assert answer_issue(conn, course_registry, issue_id, amount_minor=1234) == "resolved"
    assert conn.execute("SELECT category_id FROM economic_event WHERE event_id=?",
                        (event_id,)).fetchone()[0] == "CO-DAILY"
    current = with_imported_rules(conn, course_registry)
    context = conn.execute(
        "SELECT decision FROM audit_record WHERE action='answer_issue'"
        " AND result='ruleset_context' AND issue_id=?", (issue_id,)).fetchone()[0]
    assert json.loads(context)["ruleset_hash"] == current._ruleset_manifest["ruleset_hash"]
    assert activated["overlay_seq"]


def test_answer_requires_unique_batch_and_reuses_caller_transaction(
        conn, tmp_path, course_registry):
    issue_id, _ = _pending_amount_issue(conn, course_registry, "ambiguous", batch="batch-a")
    from bookkeeper.services.interaction import deliver_interaction_pack
    get_or_create_batch(conn, "batch-b", "weekly", "2026-06")
    deliver_interaction_pack(conn, batch_key="batch-b", registry=course_registry)
    _freeze_empty_manifest(conn, course_registry, "batch-a")
    _freeze_empty_manifest(conn, course_registry, "batch-b")
    before = _changes(conn)
    with pytest.raises(ValueError, match="batch"):
        answer_issue(conn, course_registry, issue_id, amount_minor=1234)
    assert _changes(conn) == before

    conn.execute("BEGIN IMMEDIATE")
    assert answer_issue(conn, course_registry, issue_id, amount_minor=1234,
                        batch_key="batch-a") == "resolved"
    assert conn.in_transaction
    conn.execute("ROLLBACK")
    assert conn.execute("SELECT status FROM issue WHERE issue_id=?",
                        (issue_id,)).fetchone()[0] == "pending"
