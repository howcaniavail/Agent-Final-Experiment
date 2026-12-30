"""M6 综合审查 R1：身份、证据恢复、暂存与金额永久对抗探针。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.initialization import (
    commit_import,
    prepare_initialization_batch,
    run_initialization_batch,
)
from bookkeeper.services.md_import import preview_import, replay_markdown, stage_markdown
from bookkeeper.services.parsers.markdown_import import parse_markdown
from bookkeeper.services.structuring import compute_identity_key


VISION_FIXTURES = Path(__file__).resolve().parents[1] / "samples" / "vision" / "fixtures"


def _stage(conn, tmp_path, text, *, name="history.md", source_id="history-md",
           storage_period="2026-12", store=None):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return stage_markdown(
        conn, store or EvidenceStore(tmp_path / "evidence"), path,
        source_id=source_id, platform="md_import", account_id="history",
        profile="course", storage_period=storage_period)


def _ids(conn, staged):
    return [row[0] for row in conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?"
        " ORDER BY line_start", (staged["document_id"],)).fetchall()]


def _commit(conn, registry, staged, record_ids, *, confirm_amounts=False,
            parser_version=None):
    preview = preview_import(
        conn, document_id=staged["document_id"], parser_version=parser_version,
        record_ids=record_ids)
    return commit_import(
        conn, registry, document_id=staged["document_id"],
        parser_version=parser_version, record_ids=record_ids,
        preview_hash=preview["preview_hash"], profile=Profile.COURSE,
        confirm_amounts=confirm_amounts)


def _one_row(external_id="pay-1", *, amount="12.34", direction="expense",
             order_no="order-1"):
    return f"""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID | 商户订单号 |
| --- | --- | ---: | --- | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | {amount} | CO-EDUCATION | {direction} | alipay | acc-1 | {external_id} | {order_no} |
"""


@pytest.mark.parametrize(
    ("payment_heading", "order_heading"),
    [("交易ID", "订单号"), ("支付交易号", "商户订单号")],
)
def test_parser_separates_real_payment_id_from_merchant_order_no(
        payment_heading, order_heading):
    parsed = parse_markdown(f"""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | {payment_heading} | {order_heading} |
| --- | --- | ---: | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | pay-real-1 | merchant-order-1 |
""".encode("utf-8"))

    payload = parsed["records"][0]["payload"]
    assert payload["external_id"] == "pay-real-1"
    assert payload["merchant_order_no"] == "merchant-order-1"


def test_same_file_duplicate_external_id_reuses_single_posted_expense(
        conn, tmp_path, course_registry):
    staged = _stage(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 支付交易号 |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | pay-same-row |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | pay-same-row |
""")

    result = _commit(conn, course_registry, staged, _ids(conn, staged),
                     confirm_amounts=True)

    assert [item["status"] for item in result["results"]] == ["committed", "reused"]
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM ledger_entry WHERE entry_type='expense'"
    ).fetchone()[0] == 1
    observation = conn.execute("SELECT * FROM observation").fetchone()
    assert observation["platform_record_id"] == "pay-same-row"
    assert observation["identity_key"] == compute_identity_key(
        "alipay", "acc-1", "payment", "pay-same-row")
    normalized = json.loads(observation["normalized_fields"])
    assert "merchant_order_no" not in normalized
    second = conn.execute(
        "SELECT * FROM import_record ORDER BY line_start DESC LIMIT 1").fetchone()
    refs = json.loads(second["commit_refs"])
    assert refs["canonical_observation_id"] == observation["observation_id"]
    assert refs["canonical_event_id"] == result["results"][0]["event_id"]


def test_external_id_reuses_across_source_files_and_storage_periods(
        conn, tmp_path, course_registry):
    store = EvidenceStore(tmp_path / "evidence")
    first = _stage(conn, tmp_path, _one_row("pay-cross-source"),
                   name="first.md", source_id="history-a",
                   storage_period="2026-01", store=store)
    second = _stage(conn, tmp_path, _one_row("pay-cross-source"),
                    name="second.md", source_id="history-b",
                    storage_period="2027-02", store=store)

    first_result = _commit(conn, course_registry, first, _ids(conn, first),
                           confirm_amounts=True)
    second_result = _commit(conn, course_registry, second, _ids(conn, second),
                            confirm_amounts=True)

    assert second_result["results"][0]["status"] == "reused"
    assert second_result["results"][0]["observation_id"] \
        == first_result["results"][0]["observation_id"]
    assert second_result["results"][0]["event_id"] \
        == first_result["results"][0]["event_id"]
    assert conn.execute("SELECT COUNT(*) FROM import_document").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM ledger_entry WHERE entry_type='expense'"
    ).fetchone()[0] == 1
    refs = json.loads(conn.execute(
        "SELECT commit_refs FROM import_record WHERE document_id=?",
        (second["document_id"],)).fetchone()[0])
    assert refs["canonical_observation_id"] == first_result["results"][0]["observation_id"]
    assert refs["canonical_event_id"] == first_result["results"][0]["event_id"]


def test_different_external_ids_create_separate_expenses(
        conn, tmp_path, course_registry):
    staged = _stage(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | pay-distinct-1 |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | pay-distinct-2 |
""")

    result = _commit(conn, course_registry, staged, _ids(conn, staged),
                     confirm_amounts=True)

    assert [item["status"] for item in result["results"]] == ["committed", "committed"]
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM ledger_entry WHERE entry_type='expense'"
    ).fetchone()[0] == 2


def test_same_external_id_with_changed_business_fact_is_l4_without_new_entry(
        conn, tmp_path, course_registry):
    staged = _stage(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | pay-conflict |
| 2026-01-02 | 合成书店 | 99.99 | CO-EDUCATION | expense | alipay | acc-1 | pay-conflict |
""")

    result = _commit(conn, course_registry, staged, _ids(conn, staged),
                     confirm_amounts=True)

    assert result["result"] == "failed"
    assert result["l4"]["error_code"] == "PostingConflictError"
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 1
    assert conn.execute(
        "SELECT commit_status FROM import_record ORDER BY line_start DESC LIMIT 1"
    ).fetchone()[0] == "uncommitted"


def test_nonoverlapping_rows_without_id_use_duplicate_gate_not_mapping(
        conn, tmp_path, course_registry):
    staged = _stage(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 |
| --- | --- | ---: | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 |
""")

    result = _commit(conn, course_registry, staged, _ids(conn, staged),
                     confirm_amounts=True)

    assert [item["status"] for item in result["results"]] == ["committed", "committed"]
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM import_record"
        " WHERE commit_status='identity_mapping_required'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM economic_event WHERE status='blocked'"
        " AND duplicate_status='suspected_duplicate_candidate'"
    ).fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM issue WHERE issue_type='duplicate_unresolved'"
    ).fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0


def test_merchant_order_only_does_not_confirm_identity_or_amount_duplicate(
        conn, tmp_path, course_registry):
    staged = _stage(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 订单号 |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | order-only-1 |
""")

    result = _commit(conn, course_registry, staged, _ids(conn, staged),
                     confirm_amounts=True)

    observation = conn.execute("SELECT * FROM observation").fetchone()
    assert observation["platform_record_id"] is None
    assert observation["identity_key"] != compute_identity_key(
        "alipay", "acc-1", "payment", "order-only-1")
    assert json.loads(observation["normalized_fields"])["merchant_order_no"] \
        == "order-only-1"
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (result["results"][0]["event_id"],)).fetchone()
    assert event["duplicate_status"] == "suspected_duplicate_candidate"
    assert event["status"] == "blocked"
    assert conn.execute(
        "SELECT COUNT(*) FROM issue WHERE issue_type='duplicate_unresolved'"
        " AND scope=?", (f"event:{event['event_id']}",)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0


@pytest.mark.parametrize("window", ["before_evidence_insert", "before_document_insert"])
def test_md_retry_after_parent_rollback_reuses_single_persisted_meta(
        conn, tmp_path, monkeypatch, window):
    store = EvidenceStore(tmp_path / "evidence")
    path = tmp_path / f"rollback-{window}.md"
    path.write_text(_one_row(f"md-rollback-{window}"), encoding="utf-8")
    options = dict(source_id="history-md", platform="md_import", account_id="history",
                   profile="course", storage_period="2026-12")
    if window == "before_evidence_insert":
        original = store._insert_local_evidence

        def crash(*args, **kwargs):
            raise RuntimeError("simulated_before_evidence_insert")

        monkeypatch.setattr(store, "_insert_local_evidence", crash)
    else:
        original = store.save_local

        def crash(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("simulated_before_document_insert")

        monkeypatch.setattr(store, "save_local", crash)
    with pytest.raises(RuntimeError, match=f"simulated_{window}"):
        stage_markdown(conn, store, path, **options)
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM import_document").fetchone()[0] == 0
    metas = list(store.root.rglob("*.meta.json"))
    assert len(metas) == 1
    persisted_id = json.loads(metas[0].read_text(encoding="utf-8"))["evidence_id"]
    if window == "before_evidence_insert":
        monkeypatch.setattr(store, "_insert_local_evidence", original)
    else:
        monkeypatch.setattr(store, "save_local", original)

    recovered = stage_markdown(conn, store, path, **options)

    assert recovered["evidence_id"] == persisted_id
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM import_document").fetchone()[0] == 1
    assert len(list(store.root.rglob("*.meta.json"))) == 1
    batch_key = conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (recovered["document_id"],)).fetchone()[0]
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)).fetchone()[0])
    assert checkpoint["m6_staging"]["evidence_id"] == persisted_id


@pytest.mark.parametrize("window", ["before_evidence_insert", "after_local_save"])
def test_visual_retry_after_asset_rollback_reuses_single_persisted_meta(
        conn, tmp_path, monkeypatch, window):
    from bookkeeper.services.vision import ingest_image

    store = EvidenceStore(tmp_path / "evidence")
    options = dict(
        raw_bytes=(VISION_FIXTURES / "fixed.png").read_bytes(), source_id="mock",
        platform="alipay", account_id="acc-1", profile="course",
        storage_period="2026-12", ext="png", auto_attempt=False)
    if window == "before_evidence_insert":
        original = store._insert_local_evidence

        def crash(*args, **kwargs):
            raise RuntimeError("simulated_before_evidence_insert")

        monkeypatch.setattr(store, "_insert_local_evidence", crash)
    else:
        original = store.save_local

        def crash(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("simulated_after_local_save")

        monkeypatch.setattr(store, "save_local", crash)
    with pytest.raises(RuntimeError, match=f"simulated_{window}"):
        ingest_image(conn, store, **options)
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM visual_asset").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0
    metas = list(store.root.rglob("*.meta.json"))
    assert len(metas) == 1
    persisted_id = json.loads(metas[0].read_text(encoding="utf-8"))["evidence_id"]
    if window == "before_evidence_insert":
        monkeypatch.setattr(store, "_insert_local_evidence", original)
    else:
        monkeypatch.setattr(store, "save_local", original)

    recovered = ingest_image(conn, store, **options)

    assert recovered["evidence_id"] == persisted_id
    assert conn.execute("SELECT COUNT(*) FROM visual_asset").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 1
    assert len(list(store.root.rglob("*.meta.json"))) == 1
    assert conn.execute(
        "SELECT canonical_evidence_id FROM visual_asset WHERE asset_id=?",
        (recovered["asset_id"],)).fetchone()[0] == persisted_id


def test_rejected_review_projection_does_not_invalidate_staging_snapshot(
        conn, tmp_path, course_registry):
    staged = _stage(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
|  | 缺日期 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | missing-date |
| 2026-01-03 | 合法行 | 23.45 | CO-EDUCATION | expense | alipay | acc-1 | valid-after-reject |
""")
    ids = _ids(conn, staged)

    first = _commit(conn, course_registry, staged, ids, confirm_amounts=True)

    assert [item["status"] for item in first["results"]] == ["rejected", "committed"]
    assert conn.execute(
        "SELECT review_status FROM import_record WHERE record_id=?", (ids[0],)
    ).fetchone()[0] == "blocked"
    full_preview = preview_import(conn, document_id=staged["document_id"])
    assert full_preview["total_records"] == 2
    valid_only = _commit(conn, course_registry, staged, [ids[1]],
                         confirm_amounts=True)
    assert valid_only["results"][0]["status"] == "committed"
    assert valid_only["results"][0]["reused"] is True
    replayed_selection = _commit(conn, course_registry, staged, ids,
                                 confirm_amounts=True)
    assert replayed_selection["replay"] is True
    replayed = replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"),
        document_id=staged["document_id"], parser_version="md-r1-review-replay")
    assert replayed["status"] == "succeeded"
    new_valid_id = conn.execute(
        "SELECT record_id FROM import_record WHERE parse_run_id=?"
        " ORDER BY line_start DESC LIMIT 1", (replayed["parse_run_id"],)).fetchone()[0]
    new_commit = _commit(conn, course_registry, staged, [new_valid_id],
                         confirm_amounts=True, parser_version="md-r1-review-replay")
    assert new_commit["results"][0]["status"] == "reused"
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 1


def test_md_amounts_default_unconfirmed_for_expense_and_refund(
        conn, tmp_path, course_registry):
    staged = _stage(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID | 订单号 |
| --- | --- | ---: | --- | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 20.00 | CO-EDUCATION | expense | alipay | acc-1 | default-pay | default-order |
| 2026-01-03 | 合成书店 | 5.00 | CO-EDUCATION | refund | alipay | acc-1 | default-refund | default-order |
""")

    result = _commit(conn, course_registry, staged, _ids(conn, staged))

    assert result["result"] != "failed"
    observations = conn.execute(
        "SELECT * FROM observation ORDER BY record_type").fetchall()
    assert len(observations) == 2
    for observation in observations:
        normalized = json.loads(observation["normalized_fields"])
        assert normalized["recognition_basis"] == "order_display"
        assert normalized["paid_amount_confirmed"] is False
    events = conn.execute("SELECT * FROM economic_event").fetchall()
    assert len(events) == 2
    assert all(event["recognition_basis"] == "order_display" for event in events)
    assert all(event["paid_amount_confirmed"] == 0 for event in events)
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0


def test_explicit_amount_confirmation_posts_and_is_frozen_in_checkpoint(
        conn, tmp_path, course_registry):
    staged = _stage(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID | 订单号 |
| --- | --- | ---: | --- | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 20.00 | CO-EDUCATION | expense | alipay | acc-1 | confirmed-pay | confirmed-order |
| 2026-01-03 | 合成书店 | 5.00 | CO-EDUCATION | refund | alipay | acc-1 | confirmed-refund | confirmed-order |
""")
    ids = _ids(conn, staged)
    preview = preview_import(conn, document_id=staged["document_id"], record_ids=ids)
    batch_key = conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    prepare_initialization_batch(
        conn, course_registry, batch_key=batch_key, document_id=staged["document_id"],
        record_ids=ids, preview_hash=preview["preview_hash"], profile=Profile.COURSE,
        confirm_amounts=True)
    frozen = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)).fetchone()[0])
    assert frozen["initialization"]["confirm_amounts"] is True
    with pytest.raises(ValueError, match="initialization_checkpoint_conflict"):
        prepare_initialization_batch(
            conn, course_registry, batch_key=batch_key,
            document_id=staged["document_id"], record_ids=ids,
            preview_hash=preview["preview_hash"], profile=Profile.COURSE,
            confirm_amounts=False)

    result = run_initialization_batch(conn, batch_key, course_registry)

    assert result["result"] == "completed"
    events = conn.execute("SELECT * FROM economic_event").fetchall()
    assert all(event["recognition_basis"] == "user_specified" for event in events)
    assert all(event["paid_amount_confirmed"] == 1 for event in events)
    assert conn.execute(
        "SELECT COUNT(*) FROM ledger_entry WHERE entry_type='expense'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM ledger_entry WHERE entry_type='refund_offset'"
    ).fetchone()[0] == 1
    confirmations = conn.execute(
        "SELECT * FROM audit_record WHERE action='initialization'"
        " AND result='amount_confirmed'").fetchall()
    assert len(confirmations) == 2
    assert all(json.loads(row["decision"])["confirmation"] == "user_specified"
               for row in confirmations)
    assert run_initialization_batch(conn, batch_key, course_registry)["replay"] is True
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 2


def test_explicit_amount_confirmation_does_not_bypass_duplicate_gate(
        conn, tmp_path, course_registry):
    staged = _stage(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 |
| --- | --- | ---: | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 |
""")

    result = _commit(conn, course_registry, staged, _ids(conn, staged),
                     confirm_amounts=True)

    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (result["results"][0]["event_id"],)).fetchone()
    assert event["paid_amount_confirmed"] == 1
    assert event["duplicate_status"] == "suspected_duplicate_candidate"
    assert event["status"] == "blocked"
    assert conn.execute(
        "SELECT COUNT(*) FROM issue WHERE issue_type='duplicate_unresolved'"
        " AND scope=?", (f"event:{event['event_id']}",)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0


def test_reconcile_amount_basis_whitelist_and_legacy_default(
        conn):
    from conftest import inject
    from bookkeeper.services.reconcile import process_observations

    cases = [
        ("legacy", None, None, "platform_detail", 1),
        ("screenshot", "payment_screenshot", True, "payment_screenshot", 1),
        ("exported", "exported_bill", None, "exported_bill", 1),
        ("detail", "platform_detail", None, "platform_detail", 1),
        ("user", "user_specified", True, "user_specified", 1),
        ("display", "order_display", True, "order_display", 0),
        ("illegal", "not-a-real-basis", True, "order_display", 0),
    ]
    observation_ids = []
    for label, basis, internal, _, _ in cases:
        normalized = {
            "merchant": "合成书店", "paid_at": "2026-01-02T00:00:00+08:00",
            "paid_amount_minor": 1234, "currency": "CNY",
            "consumption_kind": "ordinary_consumption",
        }
        if basis is not None:
            normalized["recognition_basis"] = basis
        if internal is not None:
            normalized["paid_amount_confirmed"] = internal
        observation_ids.append(inject(
            conn, record_id=f"basis-{label}", normalized=normalized))

    process_observations(conn, observation_ids=observation_ids)

    events = {row["event_id"]: row for row in conn.execute(
        "SELECT * FROM economic_event")}
    assert len(events) == len(cases)
    by_id = {}
    for (label, _, _, expected_basis, expected_paid), observation_id in zip(
            cases, observation_ids):
        event_id = conn.execute(
            "SELECT event_id FROM event_observation WHERE observation_id=?",
            (observation_id,)).fetchone()[0]
        event = events[event_id]
        assert (event["recognition_basis"], event["paid_amount_confirmed"]) \
            == (expected_basis, expected_paid), label
        by_id[label] = event


def test_reconcile_amount_basis_applies_to_refund_and_link_conflict(
        conn):
    from conftest import inject
    from bookkeeper.services.reconcile import process_observations

    common = {
        "merchant": "合成书店", "currency": "CNY",
        "recognition_basis": "order_display", "paid_amount_confirmed": True,
    }
    refund_id = inject(conn, record_type="refund", record_id="refund-display", normalized={
        **common, "refunded_at": "2026-01-03T00:00:00+08:00",
        "refund_amount_minor": 500, "refund_type": "historical_import",
    })
    order_id = inject(conn, record_type="order", record_id="order-conflict", normalized={
        "merchant": "合成书店", "ordered_at": "2026-01-01T00:00:00+08:00",
        "display_amount_minor": 1234, "currency": "CNY",
    })
    payment_ids = [inject(conn, record_id=f"conflict-payment-{index}", normalized={
        **common, "paid_at": "2026-01-02T00:00:00+08:00",
        "paid_amount_minor": 1234, "consumption_kind": "ordinary_consumption",
        "merchant_order_no": "order-conflict",
    }) for index in (1, 2)]

    process_observations(conn, observation_ids=[refund_id, order_id, *payment_ids])

    for observation_id in [refund_id, *payment_ids]:
        event = conn.execute(
            "SELECT e.* FROM economic_event e JOIN event_observation eo"
            " ON e.event_id=eo.event_id WHERE eo.observation_id=?",
            (observation_id,)).fetchone()
        assert event["recognition_basis"] == "order_display"
        assert event["paid_amount_confirmed"] == 0
    conflict_events = [conn.execute(
        "SELECT e.* FROM economic_event e JOIN event_observation eo"
        " ON e.event_id=eo.event_id WHERE eo.observation_id=?",
        (observation_id,)).fetchone() for observation_id in payment_ids]
    assert all(event["match_status"] == "ambiguous_blocked"
               for event in conflict_events)


@pytest.mark.parametrize("negative_direction", ["expense", "refund"])
def test_negative_markdown_amount_is_row_error_and_positive_row_survives(
        conn, tmp_path, course_registry, negative_direction):
    staged = _stage(conn, tmp_path, f"""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 负数行 | -1.23 | CO-EDUCATION | {negative_direction} | alipay | acc-1 | negative-{negative_direction} |
| 2026-01-03 | 正数行 | 4.56 | CO-EDUCATION | expense | alipay | acc-1 | positive-{negative_direction} |
""")
    rows = conn.execute(
        "SELECT * FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()
    assert (rows[0]["parse_status"], rows[0]["error_code"]) \
        == ("error", "invalid_amount")
    assert rows[1]["parse_status"] == "parsed"

    result = _commit(conn, course_registry, staged, _ids(conn, staged),
                     confirm_amounts=True)

    assert [item["status"] for item in result["results"]] \
        == ["skipped_parse_error", "committed"]
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    entry = conn.execute("SELECT * FROM ledger_entry").fetchone()
    assert entry["entry_type"] == "expense"
    assert entry["amount_minor"] == 456
