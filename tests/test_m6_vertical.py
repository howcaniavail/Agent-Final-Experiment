"""M6C 视觉、规则与端到端垂直探针。"""
import json
from pathlib import Path

from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.vision import ingest_image, promote_visual_attempt

FIXTURES = Path(__file__).resolve().parents[1] / "samples" / "vision" / "fixtures"


def _source_target(conn, **kwargs):
    """以正式 parser 落库真实来源，并用覆盖合同证明 profile。"""
    from bookkeeper.services.capture import declare_coverage
    from bookkeeper.services.context import SourceConfig
    from bookkeeper.services.structuring import parse_evidence
    from test_m3_structuring import _capture_with_evidence, _ctx, _payment_raw

    normalized = dict(kwargs["normalized"])
    account = kwargs.get("account", "acc-1")
    record_id = kwargs.get("record_id", "tx-1")
    profile = normalized.pop("_source_profile", "course")
    source_id = normalized.pop("_source_id", "alipay")
    normalized.pop("_source_platform", None)
    normalized.pop("_source_account", None)
    declare_coverage(
        conn, declaration_id=f"coverage-{record_id}", profile=profile,
        sources=[{
            "source_id": source_id, "account_id": account,
            "source_type": "payment", "account_owner": "测试人",
            "payment_methods_covered": ["mock"],
            "coverage_start": "2020-01-01", "coverage_status": "declared_complete",
        }])
    source = SourceConfig(
        source_id=source_id, account_id=account, source_type="payment",
        adapter=object(), coverage_start="2020-01-01")
    db_path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    ctx = _ctx(db_path.parent, source)
    record = {
        "tx_id": record_id,
        "merchant": normalized.get("merchant", "unknown"),
        "product": normalized.get("product", "unknown"),
        "paid_at": normalized.get("paid_at"),
        "paid_amount_minor": normalized.get("paid_amount_minor"),
        "consumption_kind": normalized.get("consumption_kind", "undetermined"),
        "merchant_order_no": normalized.get("merchant_order_no"),
    }
    capture_id, _ = _capture_with_evidence(
        conn, ctx, source, raw=_payment_raw(
            [record], start="2020-01-01", end="2030-12-31"),
        batch=f"real-{record_id}", start="2020-01-01", end="2030-12-31")
    outcome = parse_evidence(conn, ctx, source=source, capture_id=capture_id)
    assert outcome.ok and outcome.parsed_count == 1
    return conn.execute(
        "SELECT observation_id FROM observation WHERE capture_id=?",
        (capture_id,)).fetchone()[0]


def _markdown_source_target(conn, tmp_path, registry, *, record_id,
                            source_id="alipay", platform="alipay", account="acc-1",
                            profile="course"):
    """缺金额观察走允许 unknown 的正式 Markdown 导入，不绕过支付解析门禁。"""
    from bookkeeper.config import Profile
    from bookkeeper.services.capture import declare_coverage
    from bookkeeper.services.initialization import commit_import
    from bookkeeper.services.md_import import preview_import, stage_markdown

    declare_coverage(
        conn, declaration_id=f"coverage-{record_id}", profile=profile,
        sources=[{
            "source_id": source_id, "account_id": account,
            "source_type": "payment", "account_owner": "测试人",
            "payment_methods_covered": ["mock"],
            "coverage_start": "2020-01-01", "coverage_status": "declared_complete",
        }])
    path = tmp_path / f"{record_id}.md"
    path.write_text(f"""<!-- import-type: transaction -->
| 日期 | 商户 | 商品 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-12-30 | 合成书店 | 图书 |  | unknown | expense | {platform} | {account} | {record_id} |
""", encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id=source_id, platform=platform, account_id=account,
        profile=profile, storage_period="2026-12")
    staged_record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[staged_record_id])
    committed = commit_import(
        conn, registry, document_id=staged["document_id"],
        record_ids=[staged_record_id], preview_hash=preview["preview_hash"],
        profile=Profile(profile), confirm_amounts=True)
    assert committed["results"][0]["status"] == "committed"
    return committed["results"][0]


def _visual_candidate(conn, tmp_path, *, external_id=None, merchant="合成书店",
                      source_id="alipay", platform="alipay", account="acc-1",
                      profile="course", paid_at="2026-12-30T10:00:00+08:00"):
    fields = {
        "merchant": merchant, "product": "图书",
        "paid_at": paid_at, "paid_amount_minor": 1234,
        "platform_record_id": external_id,
        "consumption_kind": "ordinary_consumption",
    }
    return ingest_image(
        conn, EvidenceStore(tmp_path / "evidence"),
        raw_bytes=(FIXTURES / "fixed.png").read_bytes(), source_id=source_id,
        platform=platform, account_id=account, profile=profile,
        storage_period="2026-12", ext="png",
        input_manifest={"local_candidate": {"fields": fields}})


def test_visual_new_without_external_id_is_duplicate_blocked(
        conn, tmp_path, course_registry):
    candidate = _visual_candidate(conn, tmp_path)

    result = promote_visual_attempt(
        conn, course_registry, attempt_id=candidate["attempt"]["attempt_id"],
        confirm_personal_consumption=True)

    assert result["status"] == "blocked"
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (result["event_id"],)
    ).fetchone()
    assert event["duplicate_status"] == "suspected_duplicate_candidate"
    assert event["status"] == "blocked"
    observation = conn.execute(
        "SELECT * FROM observation WHERE observation_id=?",
        (result["observation_id"],)).fetchone()
    assert observation["platform_record_id"] is None
    assert json.loads(observation["normalized_fields"])["recognition_basis"] \
        == "payment_screenshot"
    assert conn.execute(
        "SELECT COUNT(*) FROM issue WHERE issue_type='duplicate_unresolved'"
    ).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0
    attempt = conn.execute(
        "SELECT review_status,commit_refs FROM visual_attempt WHERE attempt_id=?",
        (candidate["attempt"]["attempt_id"],)).fetchone()
    assert attempt["review_status"] == "promoted"
    assert json.loads(attempt["commit_refs"])["event_id"] == event["event_id"]



def test_visual_new_with_real_external_id_posts_through_existing_gates(
        conn, tmp_path, course_registry):
    candidate = _visual_candidate(conn, tmp_path, external_id="visual-ext-1")

    result = promote_visual_attempt(
        conn, course_registry, attempt_id=candidate["attempt"]["attempt_id"],
        confirm_personal_consumption=True)

    assert result["status"] == "posted"
    observation = conn.execute(
        "SELECT platform_record_id FROM observation WHERE observation_id=?",
        (result["observation_id"],)).fetchone()
    assert observation[0] == "visual-ext-1"
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (result["event_id"],)
    ).fetchone()
    assert event["status"] == "posted"
    assert event["category_id"] == "CO-EDUCATION"
    assert conn.execute(
        "SELECT COUNT(*) FROM ledger_entry WHERE event_id=?", (event["event_id"],)
    ).fetchone()[0] == 1



def test_visual_supplement_fills_only_unknown_fields_without_new_event(
        conn, tmp_path, course_registry):
    from bookkeeper.services.vision import supplement_event

    target = _markdown_source_target(
        conn, tmp_path, course_registry, record_id="target-supplement-1")
    event_id = target["event_id"]
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?", (event_id,)
    ).fetchone()[0] == "blocked"
    candidate = _visual_candidate(
        conn, tmp_path, external_id="target-supplement-1",
        paid_at="2026-12-30T00:00:00+08:00")

    result = supplement_event(
        conn, course_registry, attempt_id=candidate["attempt"]["attempt_id"],
        target_event_id=event_id)

    assert result["status"] == "posted"
    assert result["event_id"] == event_id
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)).fetchone()
    assert event["amount_minor"] == 1234
    assert event["status"] == "posted"
    assert conn.execute(
        "SELECT COUNT(*) FROM event_observation WHERE event_id=?", (event_id,)
    ).fetchone()[0] == 2
    assert any(p["field"] == "amount_minor" and p["adopted"]
               for p in result["proposal"])



def test_visual_supplement_same_level_conflict_preserves_original_and_opens_issue(
        conn, tmp_path, course_registry):
    from conftest import inject
    from bookkeeper.services.reconcile import process_observations
    from bookkeeper.services.vision import supplement_event

    observation_id = _source_target(
        conn, record_id="target-conflict-1", normalized={
            "merchant": "合成书店", "product": "图书",
            "paid_at": "2026-12-30T10:00:00+08:00", "paid_amount_minor": 9999,
            "consumption_kind": "ordinary_consumption",
            "recognition_basis": "payment_screenshot",
        })
    event_id = process_observations(conn, observation_ids=[observation_id])[0]
    candidate = _visual_candidate(conn, tmp_path, external_id="target-conflict-1")

    result = supplement_event(
        conn, course_registry, attempt_id=candidate["attempt"]["attempt_id"],
        target_event_id=event_id)

    assert result["status"] == "conflict"
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)).fetchone()
    assert event["amount_minor"] == 9999
    issue = conn.execute(
        "SELECT * FROM issue WHERE issue_type='evidence_supplement' AND scope=?",
        (f"event:{event_id}",)).fetchone()
    assert issue is not None
    assert json.loads(issue["resolution"])["conflicts"][0]["original"] == 9999
    attempt = conn.execute(
        "SELECT review_status FROM visual_attempt WHERE attempt_id=?",
        (candidate["attempt"]["attempt_id"],)).fetchone()
    assert attempt[0] == "conflict"
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0



def test_visual_supplement_posted_event_never_mutates_event_or_original_entry(
        conn, tmp_path, course_registry):
    from conftest import inject
    from bookkeeper.services.classify import classify_events
    from bookkeeper.services.posting import post_ready_events
    from bookkeeper.services.reconcile import process_observations
    from bookkeeper.services.vision import supplement_event

    observation_id = _source_target(
        conn, record_id="target-posted-1", normalized={
            "merchant": "合成书店", "product": "图书",
            "paid_at": "2026-12-30T10:00:00+08:00", "paid_amount_minor": 9999,
            "consumption_kind": "ordinary_consumption",
        })
    event_id = process_observations(conn, observation_ids=[observation_id])[0]
    classify_events(conn, course_registry, event_ids=[event_id])
    post_ready_events(conn, course_registry, event_ids=[event_id])
    before_event = tuple(conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)).fetchone())
    before_entry = tuple(conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (event_id,)).fetchone())
    candidate = _visual_candidate(conn, tmp_path, external_id="target-posted-1")

    result = supplement_event(
        conn, course_registry, attempt_id=candidate["attempt"]["attempt_id"],
        target_event_id=event_id)

    assert result["status"] == "conflict"
    assert tuple(conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)).fetchone()) \
        == before_event
    assert tuple(conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (event_id,)).fetchone()) \
        == before_entry


def test_visual_supplement_rejects_cross_account_target(conn, tmp_path, course_registry):
    import pytest
    from conftest import inject
    from bookkeeper.services.reconcile import process_observations
    from bookkeeper.services.vision import BusinessReject, supplement_event

    observation_id = _source_target(
        conn, account="acc-other", record_id="target-cross-account", normalized={
            "merchant": "合成书店", "product": "图书",
            "paid_at": "2026-12-30T10:00:00+08:00", "paid_amount_minor": 1234,
            "consumption_kind": "ordinary_consumption",
        })
    event_id = process_observations(conn, observation_ids=[observation_id])[0]
    candidate = _visual_candidate(conn, tmp_path)

    with pytest.raises(BusinessReject, match="visual_target_scope_mismatch"):
        supplement_event(
            conn, course_registry, attempt_id=candidate["attempt"]["attempt_id"],
            target_event_id=event_id)
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1



def test_empty_imported_rules_are_exact_base_registry_copy(conn, course_registry):
    from bookkeeper.services.rules import match_rule, with_imported_rules

    effective = with_imported_rules(conn, course_registry)

    assert effective is not course_registry
    assert effective.version == course_registry.version
    assert effective.rules == course_registry.rules
    assert effective.rules is not course_registry.rules
    assert effective.categories == course_registry.categories
    assert effective.fallback_targets == course_registry.fallback_targets
    normalized = {"product": "图书", "merchant": "书店"}
    assert match_rule(effective, normalized) == match_rule(course_registry, normalized)



def test_rule_activation_requires_confirmation_and_respects_business_date(
        conn, tmp_path, course_registry):
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.initialization import confirm_imported_rule
    from bookkeeper.services.md_import import preview_import, stage_markdown
    from bookkeeper.services.rules import match_rule, with_imported_rules

    source = Path(__file__).resolve().parents[1] / "samples" / "md_import" / "fixtures" / "rule_draft.md"
    path = tmp_path / "valid_rule.md"
    path.write_text(source.read_text(encoding="utf-8").replace(
        "PE-BOOK", "CO-EDUCATION"), encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id="history-md", platform="md_import", account_id="history",
        profile="course", storage_period="2026-12")
    record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    assert with_imported_rules(conn, course_registry).rules == course_registry.rules
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record_id])

    activated = confirm_imported_rule(
        conn, course_registry, record_id=record_id,
        preview_hash=preview["preview_hash"], profile="course",
        confirmed_by="审核人", reason="确认历史分类规则")

    effective = with_imported_rules(conn, course_registry)
    assert len(effective.rules) == len(course_registry.rules) + 1
    normalized = {"merchant": "合成书店", "product": "教材", "platform": "alipay"}
    assert match_rule(effective, normalized) is None
    assert match_rule(effective, normalized, as_of_date="2025-12-31") is None
    matched = match_rule(effective, normalized, as_of_date="2026-06-01")
    assert matched["rule_id"] == "MD-RULE-001"
    assert matched["target_category"] == "CO-EDUCATION"
    assert activated["overlay_seq"] == matched["overlay_seq"]
    saved = conn.execute(
        "SELECT * FROM imported_rule WHERE overlay_seq=?",
        (activated["overlay_seq"],)).fetchone()
    assert saved["status"] == "active"
    assert saved["confirmed_by"] == "审核人"
    assert json.loads(saved["payload_json"])["confirmation_reason"] \
        == "确认历史分类规则"



def _activate_course_rule(conn, tmp_path, registry, name, *,
                          merchant="合成书店", target="CO-EDUCATION",
                          rule_version="1", supersedes=None):
    from bookkeeper.services.initialization import confirm_imported_rule
    from bookkeeper.services.md_import import preview_import, stage_markdown

    source = Path(__file__).resolve().parents[1] / "samples" / "md_import" / "fixtures" / "rule_draft.md"
    path = tmp_path / f"{name}.md"
    text = source.read_text(encoding="utf-8").replace("PE-BOOK", target)
    text = text.replace("合成书店", merchant)
    path.write_text(text, encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id=f"history-{name}", platform="md_import", account_id="history",
        profile="course", storage_period="2026-12")
    record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record_id])
    return confirm_imported_rule(
        conn, registry, record_id=record_id,
        preview_hash=preview["preview_hash"], profile="course",
        confirmed_by="审核人", reason=f"确认{name}", rule_version=rule_version,
        supersedes_overlay_seq=supersedes)


def test_rule_supersede_preserves_exact_historical_manifest(
        conn, tmp_path, course_registry):
    import hashlib
    from bookkeeper.services.rules import match_rule, with_imported_rules

    first = _activate_course_rule(conn, tmp_path, course_registry, "rule-v1")
    second = _activate_course_rule(
        conn, tmp_path, course_registry, "rule-v2", merchant="替代书店",
        target="CO-DAILY", rule_version="2",
        supersedes=first["overlay_seq"])

    old = conn.execute(
        "SELECT * FROM imported_rule WHERE overlay_seq=?",
        (first["overlay_seq"],)).fetchone()
    new = conn.execute(
        "SELECT * FROM imported_rule WHERE overlay_seq=?",
        (second["overlay_seq"],)).fetchone()
    assert old["status"] == "superseded"
    assert new["status"] == "active"
    assert new["supersedes_overlay_seq"] == old["overlay_seq"]
    current = with_imported_rules(conn, course_registry)
    current_overlays = [r for r in current.rules if r.get("_imported")]
    assert [(r["overlay_seq"], r["rule_version"]) for r in current_overlays] \
        == [(second["overlay_seq"], "2")]
    assert match_rule(
        current, {"merchant": "替代书店", "product": "教材"},
        as_of_date="2026-06-01")["target_category"] == "CO-DAILY"

    manifest = {
        "base_version": course_registry.version,
        "overlays": [{key: old[key] for key in (
            "overlay_seq", "rule_id", "rule_version", "payload_hash")}],
    }
    manifest["ruleset_hash"] = hashlib.sha256(json.dumps(
        manifest, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")).hexdigest()
    historical = with_imported_rules(
        conn, course_registry, manifest=manifest, max_seq=0)
    historical_overlays = [r for r in historical.rules if r.get("_imported")]
    assert [(r["overlay_seq"], r["rule_version"]) for r in historical_overlays] \
        == [(first["overlay_seq"], "1")]
    assert match_rule(
        historical, {"merchant": "合成书店", "product": "教材"},
        as_of_date="2026-06-01")["target_category"] == "CO-EDUCATION"
    assert match_rule(
        historical, {"merchant": "替代书店"},
        as_of_date="2026-06-01") is None



def test_initialization_batch_uses_frozen_rule_after_supersede(
        conn, tmp_path, course_registry):
    from bookkeeper.config import Profile
    from bookkeeper.services.initialization import (
        prepare_initialization_batch, run_initialization_batch)
    from bookkeeper.services.md_import import preview_import, stage_markdown

    first = _activate_course_rule(
        conn, tmp_path, course_registry, "frozen-v1", merchant="初始书店")
    path = tmp_path / "frozen-transaction.md"
    path.write_text("""<!-- import-type: transaction -->
| 日期 | 商户 | 商品 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-06-02 | 初始书店 | 教材 | 12.34 | unknown | expense | alipay | acc-1 | frozen-rule-ext |
""", encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id="frozen-history", platform="alipay", account_id="acc-1",
        profile="course", storage_period="2026-06")
    record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record_id])
    batch_key = conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    prepare_initialization_batch(
        conn, course_registry, batch_key=batch_key,
        document_id=staged["document_id"], record_ids=[record_id],
        preview_hash=preview["preview_hash"], profile=Profile.COURSE, confirm_amounts=True)
    frozen = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()[0])["initialization"]["imported_ruleset_manifest"]
    assert [row["overlay_seq"] for row in frozen["overlays"]] \
        == [first["overlay_seq"]]

    second = _activate_course_rule(
        conn, tmp_path, course_registry, "frozen-v2", merchant="当前书店",
        target="CO-DAILY", rule_version="2",
        supersedes=first["overlay_seq"])
    assert second["overlay_seq"] != first["overlay_seq"]
    result = run_initialization_batch(conn, batch_key, course_registry)

    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (result["results"][record_id]["event_id"],)).fetchone()
    assert event["category_id"] == "CO-EDUCATION"
    assert event["status"] == "posted"
    replayed = run_initialization_batch(conn, batch_key, course_registry)
    assert replayed["replay"] is True
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1



def test_visual_supplement_conflict_replay_is_noop_and_preserves_posted_entry(
        conn, tmp_path, course_registry):
    from conftest import inject
    from bookkeeper.services.classify import classify_events
    from bookkeeper.services.posting import post_ready_events
    from bookkeeper.services.reconcile import process_observations
    from bookkeeper.services.vision import supplement_event

    observation_id = _source_target(
        conn, record_id="target-conflict-replay", normalized={
            "merchant": "合成书店", "product": "图书",
            "paid_at": "2026-12-30T10:00:00+08:00", "paid_amount_minor": 9999,
            "consumption_kind": "ordinary_consumption",
        })
    event_id = process_observations(conn, observation_ids=[observation_id])[0]
    classify_events(conn, course_registry, event_ids=[event_id])
    post_ready_events(conn, course_registry, event_ids=[event_id])
    candidate = _visual_candidate(
        conn, tmp_path, external_id="target-conflict-replay")
    attempt_id = candidate["attempt"]["attempt_id"]
    first = supplement_event(
        conn, course_registry, attempt_id=attempt_id, target_event_id=event_id)
    assert first["status"] == "conflict"
    before_event = tuple(conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)).fetchone())
    before_entry = tuple(conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (event_id,)).fetchone())
    before_counts = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("observation", "event_observation", "issue", "ledger_entry")
    }

    replayed = supplement_event(
        conn, course_registry, attempt_id=attempt_id, target_event_id=event_id)

    assert replayed["status"] == "reused"
    assert replayed["observation_id"] == first["observation_id"]
    assert replayed["event_id"] == event_id
    assert tuple(conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?", (event_id,)).fetchone()) \
        == before_event
    assert tuple(conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (event_id,)).fetchone()) \
        == before_entry
    assert {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in before_counts
    } == before_counts
    assert conn.execute(
        "SELECT COUNT(*) FROM issue WHERE issue_type='evidence_supplement'"
    ).fetchone()[0] == 1



def test_imported_rule_is_profile_scoped_and_cross_profile_confirmation_is_noop(
        conn, tmp_path, course_registry, personal_registry):
    import pytest
    from bookkeeper.services.initialization import confirm_imported_rule
    from bookkeeper.services.md_import import preview_import
    from bookkeeper.services.rules import match_rule, with_imported_rules

    activated = _activate_course_rule(
        conn, tmp_path, course_registry, "course-only", merchant="课程书店")
    record_id = conn.execute(
        "SELECT source_record_id FROM imported_rule WHERE overlay_seq=?",
        (activated["overlay_seq"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=conn.execute(
            "SELECT document_id FROM import_record WHERE record_id=?",
            (record_id,)).fetchone()[0], record_ids=[record_id])
    personal = with_imported_rules(conn, personal_registry)
    assert personal.rules == personal_registry.rules
    assert personal.version == personal_registry.version
    assert match_rule(
        personal, {"merchant": "课程书店", "product": "教材"},
        as_of_date="2026-06-01") is None
    before = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("imported_rule", "issue", "audit_record")
    }

    with pytest.raises(ValueError, match="import_profile_mismatch"):
        confirm_imported_rule(
            conn, personal_registry, record_id=record_id,
            preview_hash=preview["preview_hash"], profile="personal",
            confirmed_by="越权审核人", reason="不得跨配置确认")

    assert {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in before
    } == before
    assert conn.execute(
        "SELECT profile FROM imported_rule WHERE overlay_seq=?",
        (activated["overlay_seq"],)).fetchone()[0] == "course"



def test_imported_refund_flows_through_monthly_and_annual_close_once(
        conn, tmp_path, course_registry):
    from bookkeeper.config import Profile
    from bookkeeper.services.annual import begin_annual_close, finalize_annual_close
    from bookkeeper.services.initialization import commit_import
    from bookkeeper.services.md_import import preview_import, stage_markdown
    from bookkeeper.services.periods import begin_monthly_close, finalize_monthly_close

    path = tmp_path / "refund-close.md"
    path.write_text("""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID | 订单号 |
| --- | --- | ---: | --- | --- | --- | --- | --- | --- |
| 2026-10-10 | 合成书店 | 20.00 | CO-EDUCATION | expense | alipay | acc-1 | md-close-pay | md-close-order |
| 2026-10-12 | 合成书店 | 5.00 | CO-EDUCATION | refund | alipay | acc-1 | md-close-refund | md-close-order |
""", encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id="refund-close", platform="alipay", account_id="acc-1",
        profile="course", storage_period="2026-10")
    record_ids = [row[0] for row in conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=record_ids)
    committed = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=record_ids, preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)
    original_event_id = committed["results"][0]["event_id"]
    original_entry_id = conn.execute(
        "SELECT entry_id FROM ledger_entry WHERE event_id=? AND entry_type='expense'",
        (original_event_id,)).fetchone()[0]

    begin_monthly_close(
        conn, course_registry, period="2026-10",
        as_of_at="2026-11-01T09:00:00+08:00")
    monthly = finalize_monthly_close(
        conn, course_registry, period="2026-10",
        as_of_at="2026-11-08T09:00:00+08:00")
    begin_monthly_close(
        conn, course_registry, period="2026-12",
        as_of_at="2027-01-01T09:00:00+08:00")
    december = finalize_monthly_close(
        conn, course_registry, period="2026-12",
        as_of_at="2027-01-08T09:00:00+08:00")
    begin_annual_close(
        conn, course_registry, year="2026",
        as_of_at="2027-01-10T09:00:00+08:00")
    annual = finalize_annual_close(
        conn, course_registry, year="2026",
        as_of_at="2027-01-10T10:00:00+08:00")

    assert monthly["status"] == december["status"] == annual["status"] == "sealed"
    assert monthly["report"]["totals"] == {
        "original_expense_minor": 2000,
        "same_period_refund_minor": 500,
        "cross_period_adjustment_minor": 0,
        "net_expense_minor": 1500,
    }
    assert annual["report"]["totals"] == {
        "original_expense_minor": 2000,
        "same_year_refund_minor": 500,
        "net_expense_minor": 1500,
        "cross_year_refund_adjustment_minor": 0,
    }
    entries = conn.execute(
        "SELECT entry_id,entry_type FROM ledger_entry WHERE event_id=?"
        " ORDER BY entry_type", (original_event_id,)).fetchall()
    assert [(row["entry_id"], row["entry_type"]) for row in entries] \
        == [(original_entry_id, "expense")]
    assert conn.execute(
        "SELECT COUNT(*) FROM refund_allocation WHERE original_event_id=?"
        " AND allocated_amount_minor=500", (original_event_id,)).fetchone()[0] == 1
