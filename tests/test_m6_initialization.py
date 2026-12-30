"""M6C 初始化提交的逐行为回归探针。"""
import json

from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.initialization import commit_import
from bookkeeper.services.md_import import preview_import, replay_markdown, stage_markdown


def _stage_transactions(conn, tmp_path, text):
    path = tmp_path / "history.md"
    path.write_text(text, encoding="utf-8")
    return stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id="history-md", platform="md_import", account_id="history",
        profile="course", storage_period="2026-12")


def test_commit_processes_only_selected_records_and_blocks_missing_external_id(
        conn, tmp_path, course_registry):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 |
| --- | --- | ---: | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | PE-BOOK | expense | alipay | acc-1 |
| 2026-01-03 | 不应处理 | 99.00 | PE-FOOD | expense | alipay | acc-1 |
""")
    selected = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?"
        " ORDER BY line_start LIMIT 1", (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[selected])

    result = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[selected], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    rows = conn.execute(
        "SELECT * FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()
    assert rows[0]["commit_status"] == "committed"
    assert rows[1]["commit_status"] == "uncommitted"
    assert result["results"][0]["record_id"] == selected
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    observation = conn.execute("SELECT * FROM observation").fetchone()
    assert observation["platform"] == "alipay"
    assert observation["account"] == "acc-1"
    assert observation["platform_record_id"] is None
    assert observation["identity_key"] != observation["platform_record_id"]
    event = conn.execute("SELECT * FROM economic_event").fetchone()
    assert event["status"] == "blocked"
    assert event["amount_minor"] == 1234
    assert json.loads(observation["normalized_fields"])["merchant"] == "合成书店"
    assert conn.execute(
        "SELECT COUNT(*) FROM issue WHERE issue_type='duplicate_unresolved'"
    ).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 0


def test_same_business_intent_reuses_canonical_records_across_parser_runs(
        conn, tmp_path, course_registry):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | PE-BOOK | expense | alipay | acc-1 | ext-1 |
""")

    def selected_preview(parse_run_id):
        record_id = conn.execute(
            "SELECT record_id FROM import_record WHERE parse_run_id=?",
            (parse_run_id,)).fetchone()[0]
        return record_id, preview_import(
            conn, document_id=staged["document_id"], record_ids=[record_id])

    first_id, first_preview = selected_preview(staged["parse_run_id"])
    first = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[first_id], preview_hash=first_preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)
    replayed = replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"),
        document_id=staged["document_id"], parser_version="md-test-2.0")
    second_id, second_preview = selected_preview(replayed["parse_run_id"])

    second = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[second_id], preview_hash=second_preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    first_result = first["results"][0]
    second_result = second["results"][0]
    assert second_result["status"] == "reused"
    assert second_result["observation_id"] == first_result["observation_id"]
    assert second_result["event_id"] == first_result["event_id"]
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    rows = conn.execute(
        "SELECT * FROM import_record ORDER BY created_at,record_id").fetchall()
    assert {row["commit_status"] for row in rows} == {"committed", "reused"}
    assert len({row["committed_intent_hash"] for row in rows}) == 1
    refs = json.loads(rows[-1]["commit_refs"])
    assert refs["canonical_observation_id"] == first_result["observation_id"]
    assert refs["canonical_event_id"] == first_result["event_id"]
    assert refs["original_parse_run_id"] == staged["parse_run_id"]
    assert refs["source_parse_run_id"] == replayed["parse_run_id"]


def test_changed_platform_id_business_fact_is_l4_without_touching_canonical_event(
        conn, tmp_path, course_registry):
    from bookkeeper.services.parsers.markdown_import import content_hash

    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | PE-BOOK | expense | alipay | acc-1 | ext-1 |
""")
    first_id = conn.execute(
        "SELECT record_id FROM import_record WHERE parse_run_id=?",
        (staged["parse_run_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[first_id])
    first = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[first_id], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)["results"][0]
    replayed = replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"),
        document_id=staged["document_id"], parser_version="md-test-2.0")
    second = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=?",
        (replayed["parse_run_id"],)).fetchone()
    changed = json.loads(second["payload_json"])
    changed["amount_minor"] = 9999
    conn.execute(
        "UPDATE import_record SET payload_json=?,payload_hash=? WHERE record_id=?",
        (json.dumps(changed, ensure_ascii=False), content_hash(changed),
         second["record_id"]))
    run = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (second["parse_run_id"],)).fetchone()
    snapshot = json.loads(run["result_payload"])
    snapshot["records"][0]["payload"] = changed
    snapshot["records"][0]["payload_hash"] = content_hash(changed)
    conn.execute(
        "UPDATE parse_run SET result_payload=? WHERE parse_run_id=?",
        (json.dumps(snapshot, ensure_ascii=False), second["parse_run_id"]))
    changed_preview = preview_import(
        conn, document_id=staged["document_id"],
        record_ids=[second["record_id"]])

    result = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[second["record_id"]],
        preview_hash=changed_preview["preview_hash"], profile=Profile.COURSE,
        confirm_amounts=True)

    assert result["result"] == "failed"
    assert result["l4"]["error_code"] == "PostingConflictError"
    assert result["results"] == []
    saved = conn.execute(
        "SELECT * FROM import_record WHERE record_id=?",
        (second["record_id"],)).fetchone()
    assert saved["commit_status"] == "uncommitted"
    assert saved["committed_observation_id"] is None
    assert saved["committed_event_id"] is None
    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (first["event_id"],)).fetchone()
    assert event["amount_minor"] == 1234
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1



def test_nonoverlapping_same_business_rows_use_duplicate_gate_not_identity_mapping(
        conn, tmp_path, course_registry):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 |
| --- | --- | ---: | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | PE-BOOK | expense | alipay | acc-1 |
| 2026-01-02 | 合成书店 | 12.34 | PE-BOOK | expense | alipay | acc-1 |
""")
    ids = [row[0] for row in conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=ids)

    result = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=ids, preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    assert [r["status"] for r in result["results"]] == [
        "committed", "committed"]
    second = conn.execute(
        "SELECT * FROM import_record WHERE record_id=?", (ids[1],)).fetchone()
    assert second["commit_status"] == "committed"
    assert second["committed_observation_id"] is not None
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM issue WHERE issue_type='duplicate_unresolved'"
    ).fetchone()[0] == 2



def test_repeated_commit_of_same_record_is_a_committed_noop(
        conn, tmp_path, course_registry):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | PE-BOOK | expense | alipay | acc-1 | ext-1 |
""")
    record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record_id])
    first = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[record_id], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    second = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[record_id], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    assert second["results"][0]["status"] == "committed"
    assert second["results"][0]["reused"] is True
    assert second["results"][0]["event_id"] == first["results"][0]["event_id"]
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    saved = conn.execute(
        "SELECT commit_status FROM import_record WHERE record_id=?",
        (record_id,)).fetchone()
    assert saved[0] == "committed"



def test_fully_identified_expense_posts_inside_its_record_transaction(
        conn, tmp_path, course_registry):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | ext-post-1 |
""")
    record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record_id])

    result = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[record_id], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    event = conn.execute(
        "SELECT * FROM economic_event WHERE event_id=?",
        (result["results"][0]["event_id"],)).fetchone()
    assert event["status"] == "posted"
    entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE event_id=?", (event["event_id"],)
    ).fetchone()
    assert entry["amount_minor"] == 1234
    assert entry["entry_type"] == "expense"



def test_imported_refund_allocates_only_to_its_identified_original(
        conn, tmp_path, course_registry):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID | 订单号 |
| --- | --- | ---: | --- | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | pay-refund-1 | order-refund-1 |
| 2026-01-03 | 合成书店 | 2.34 | CO-EDUCATION | refund | alipay | acc-1 | refund-1 | order-refund-1 |
""")
    ids = [row[0] for row in conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=ids)

    result = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=ids, preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    refund_event_id = result["results"][1]["event_id"]
    allocation = conn.execute(
        "SELECT * FROM refund_allocation WHERE refund_event_id=?",
        (refund_event_id,)).fetchone()
    assert allocation["allocated_amount_minor"] == 234
    assert allocation["original_event_id"] == result["results"][0]["event_id"]
    refund_entry = conn.execute(
        "SELECT * FROM ledger_entry WHERE entry_id=?",
        (allocation["ledger_entry_id"],)).fetchone()
    assert refund_entry["entry_type"] == "refund_offset"
    assert refund_entry["amount_minor"] == 234



def test_parser_representation_difference_does_not_change_business_intent(
        conn, tmp_path, course_registry):
    from bookkeeper.services.parsers.markdown_import import content_hash

    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | ext-repr-1 |
""")
    first_id = conn.execute(
        "SELECT record_id FROM import_record WHERE parse_run_id=?",
        (staged["parse_run_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[first_id])
    first = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[first_id], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)["results"][0]
    replayed = replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"),
        document_id=staged["document_id"], parser_version="md-test-2.0")
    second = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=?",
        (replayed["parse_run_id"],)).fetchone()
    changed = json.loads(second["payload_json"])
    changed["parser_display_only"] = {"amount": "￥12.34"}
    conn.execute(
        "UPDATE import_record SET payload_json=?,payload_hash=? WHERE record_id=?",
        (json.dumps(changed, ensure_ascii=False), content_hash(changed),
         second["record_id"]))
    run = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (second["parse_run_id"],)).fetchone()
    snapshot = json.loads(run["result_payload"])
    snapshot["records"][0]["payload"] = changed
    snapshot["records"][0]["payload_hash"] = content_hash(changed)
    conn.execute(
        "UPDATE parse_run SET result_payload=? WHERE parse_run_id=?",
        (json.dumps(snapshot, ensure_ascii=False), second["parse_run_id"]))
    second_preview = preview_import(
        conn, document_id=staged["document_id"],
        record_ids=[second["record_id"]])

    reused = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[second["record_id"]],
        preview_hash=second_preview["preview_hash"], profile=Profile.COURSE, confirm_amounts=True)

    assert reused["results"][0]["status"] == "reused"
    assert reused["results"][0]["event_id"] == first["event_id"]
    rows = conn.execute("SELECT * FROM import_record").fetchall()
    assert len({row["committed_intent_hash"] for row in rows}) == 1
    refs = json.loads(conn.execute(
        "SELECT commit_refs FROM import_record WHERE record_id=?",
        (second["record_id"],)).fetchone()[0])
    assert refs["canonical_committed_record_id"] == first_id
    assert refs["original_committed_parse_run_id"] == staged["parse_run_id"]
    assert refs["original_result_payload_hash"]



def test_changed_record_key_with_committed_line_overlap_requires_mapping(
        conn, tmp_path, course_registry):
    from bookkeeper.services.parsers.markdown_import import record_key

    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | ext-boundary-1 |
""")
    first = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=?",
        (staged["parse_run_id"],)).fetchone()
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[first["record_id"]])
    commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[first["record_id"]], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)
    replayed = replay_markdown(
        conn, EvidenceStore(tmp_path / "evidence"),
        document_id=staged["document_id"], parser_version="md-test-2.0")
    second = conn.execute(
        "SELECT * FROM import_record WHERE parse_run_id=?",
        (replayed["parse_run_id"],)).fetchone()
    changed_raw = second["raw_text"] + " <!-- parser representation -->"
    changed_key = record_key(
        second["line_start"], second["line_end"], changed_raw)
    conn.execute(
        "UPDATE import_record SET raw_text=?,record_key=? WHERE record_id=?",
        (changed_raw, changed_key, second["record_id"]))
    run = conn.execute(
        "SELECT result_payload FROM parse_run WHERE parse_run_id=?",
        (second["parse_run_id"],)).fetchone()
    snapshot = json.loads(run["result_payload"])
    snapshot["records"][0]["raw_text"] = changed_raw
    snapshot["records"][0]["record_key"] = changed_key
    conn.execute(
        "UPDATE parse_run SET result_payload=? WHERE parse_run_id=?",
        (json.dumps(snapshot, ensure_ascii=False), second["parse_run_id"]))
    second_preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[second["record_id"]])

    result = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[second["record_id"]],
        preview_hash=second_preview["preview_hash"], profile=Profile.COURSE, confirm_amounts=True)

    assert result["results"][0]["status"] == "identity_mapping_required"
    saved = conn.execute(
        "SELECT commit_status FROM import_record WHERE record_id=?",
        (second["record_id"],)).fetchone()
    assert saved[0] == "identity_mapping_required"
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1



def test_missing_row_account_inherits_only_document_default_scope(
        conn, tmp_path, course_registry):
    path = tmp_path / "history-default-account.md"
    path.write_text("""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 交易ID |
| --- | --- | ---: | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | ext-default-account |
""", encoding="utf-8")
    staged = stage_markdown(
        conn, EvidenceStore(tmp_path / "evidence"), path,
        source_id="history-md", platform="alipay", account_id="acc-document",
        profile="course", storage_period="2026-12")
    record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record_id])

    result = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[record_id], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    observation = conn.execute(
        "SELECT * FROM observation WHERE observation_id=?",
        (result["results"][0]["observation_id"],)).fetchone()
    assert observation["platform"] == "alipay"
    assert observation["account"] == "acc-document"
    assert conn.execute(
        "SELECT status FROM economic_event WHERE event_id=?",
        (result["results"][0]["event_id"],)).fetchone()[0] == "posted"



def test_initialization_batch_freezes_selection_and_resumes_without_duplicates(
        conn, tmp_path, course_registry):
    from bookkeeper.services.initialization import (
        prepare_initialization_batch, run_initialization_batch)

    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | ext-batch-1 |
| 2026-01-03 | 合成书店 | 2.34 | CO-EDUCATION | expense | alipay | acc-1 | ext-batch-2 |
""")
    ids = [row[0] for row in conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=ids)
    batch_key = conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]

    prepared = prepare_initialization_batch(
        conn, course_registry, batch_key=batch_key,
        document_id=staged["document_id"], record_ids=ids,
        preview_hash=preview["preview_hash"], profile=Profile.COURSE, confirm_amounts=True)
    frozen = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()[0])
    assert frozen["initialization"]["record_ids"] == ids
    assert frozen["initialization"]["preview_hash"] == preview["preview_hash"]
    assert frozen["initialization"]["parse_run_id"] == staged["parse_run_id"]
    assert prepared["batch_key"] == batch_key

    first = run_initialization_batch(conn, batch_key, course_registry)
    second = run_initialization_batch(conn, batch_key, course_registry)

    assert first["result"] == "completed"
    assert second["replay"] is True
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 2
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()[0])["initialization"]
    assert len(checkpoint["record_results"]) == 2
    assert all(item["status"] == "committed"
               for item in checkpoint["record_results"].values())



def test_crash_after_record_commit_before_checkpoint_replays_without_duplicate(
        conn, tmp_path, course_registry, monkeypatch):
    import bookkeeper.services.initialization as service

    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | ext-crash-checkpoint |
""")
    record_id = conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[record_id])
    batch_key = conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    service.prepare_initialization_batch(
        conn, course_registry, batch_key=batch_key,
        document_id=staged["document_id"], record_ids=[record_id],
        preview_hash=preview["preview_hash"], profile=Profile.COURSE, confirm_amounts=True)

    def crash(point):
        if point == "initialization_after_record_commit":
            raise RuntimeError("simulated_checkpoint_crash")

    monkeypatch.setattr(service, "fault_inject", crash)
    try:
        service.run_initialization_batch(conn, batch_key, course_registry)
        raise AssertionError("expected checkpoint crash")
    except RuntimeError as exc:
        assert str(exc) == "simulated_checkpoint_crash"
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 1
    checkpoint = json.loads(conn.execute(
        "SELECT checkpoint FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()[0])
    assert checkpoint["initialization"]["record_results"] == {}

    monkeypatch.setattr(service, "fault_inject", lambda point: None)
    recovered = service.run_initialization_batch(conn, batch_key, course_registry)
    assert recovered["result"] == "completed"
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 1



def test_uncommitted_event_and_entry_failures_roll_back_and_recover(
        conn, tmp_path, course_registry, monkeypatch):
    import bookkeeper.services.initialization as service
    import pytest

    for failure_point in ("event", "entry"):
        staged = _stage_transactions(conn, tmp_path, f"""<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | ext-crash-{failure_point} |
""")
        record_id = conn.execute(
            "SELECT record_id FROM import_record WHERE document_id=? ORDER BY rowid DESC",
            (staged["document_id"],)).fetchone()[0]
        preview = preview_import(
            conn, document_id=staged["document_id"], record_ids=[record_id])
        batch_key = conn.execute(
            "SELECT init_batch_key FROM import_document WHERE document_id=?",
            (staged["document_id"],)).fetchone()[0]
        service.prepare_initialization_batch(
            conn, course_registry, batch_key=batch_key,
            document_id=staged["document_id"], record_ids=[record_id],
            preview_hash=preview["preview_hash"], profile=Profile.COURSE, confirm_amounts=True)
        if failure_point == "event":
            original = service.process_observation_subset
        else:
            original = service.post_ready_events

        def crash_after_write(*args, __original=original, **kwargs):
            __original(*args, **kwargs)
            raise RuntimeError(f"simulated_{failure_point}_crash")

        target = ("process_observation_subset" if failure_point == "event"
                  else "post_ready_events")
        monkeypatch.setattr(service, target, crash_after_write)
        with pytest.raises(RuntimeError, match=f"simulated_{failure_point}_crash"):
            service.run_initialization_batch(conn, batch_key, course_registry)
        assert not conn.in_transaction
        saved = conn.execute(
            "SELECT commit_status FROM import_record WHERE record_id=?",
            (record_id,)).fetchone()[0]
        assert saved == "uncommitted"
        assert conn.execute(
            "SELECT COUNT(*) FROM observation WHERE evidence_ref=?",
            (staged["evidence_id"],)).fetchone()[0] == 0
        monkeypatch.setattr(service, target, original)
        recovered = service.run_initialization_batch(conn, batch_key, course_registry)
        assert recovered["result"] == "completed"
        assert conn.execute(
            "SELECT COUNT(*) FROM observation WHERE evidence_ref=?",
            (staged["evidence_id"],)).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM ledger_entry le JOIN economic_event e"
            " ON e.event_id=le.event_id JOIN event_observation eo"
            " ON eo.event_id=e.event_id JOIN observation o"
            " ON o.observation_id=eo.observation_id WHERE o.evidence_ref=?",
            (staged["evidence_id"],)).fetchone()[0] == 1



def test_database_failure_rolls_back_current_item_stops_later_items_and_marks_failed(
        conn, tmp_path, course_registry, monkeypatch):
    import sqlite3
    import bookkeeper.services.initialization as service

    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | ext-l4-1 |
| 2026-01-03 | 合成书店 | 23.45 | CO-EDUCATION | expense | alipay | acc-1 | ext-l4-2 |
""")
    ids = [row[0] for row in conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=ids)
    batch_key = conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    service.prepare_initialization_batch(
        conn, course_registry, batch_key=batch_key,
        document_id=staged["document_id"], record_ids=ids,
        preview_hash=preview["preview_hash"], profile=Profile.COURSE, confirm_amounts=True)

    def fail_event(*args, **kwargs):
        raise sqlite3.IntegrityError("injected_unique_failure")

    monkeypatch.setattr(service, "process_observation_subset", fail_event)
    result = service.run_initialization_batch(conn, batch_key, course_registry)

    assert result["result"] == "failed"
    assert result["l4"]["error_code"] == "IntegrityError"
    assert not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 0
    assert [row[0] for row in conn.execute(
        "SELECT commit_status FROM import_record ORDER BY line_start").fetchall()
    ] == ["uncommitted", "uncommitted"]
    batch = conn.execute(
        "SELECT current_stage,result FROM batch WHERE batch_key=?", (batch_key,)
    ).fetchone()
    assert tuple(batch) == ("failed", "failed")



def test_missing_required_business_field_rejects_only_current_record(
        conn, tmp_path, course_registry):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 缺账户 | 12.34 | CO-EDUCATION | expense | unknown | unknown | missing-account |
| 2026-01-03 | 合法行 | 23.45 | CO-EDUCATION | expense | alipay | acc-1 | valid-after-missing |
""")
    # 文档默认值不是 unknown 时，行内 unknown 才允许继承；本探针显式清空默认账户。
    conn.execute(
        "UPDATE import_document SET platform='unknown',account_id='unknown'"
        " WHERE document_id=?", (staged["document_id"],))
    ids = [row[0] for row in conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=ids)

    result = commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=ids, preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)

    assert [item["status"] for item in result["results"]] \
        == ["rejected", "committed"]
    assert result["results"][0]["error_code"] \
        == "required_import_field_unknown:platform"
    rows = conn.execute(
        "SELECT commit_status FROM import_record ORDER BY line_start").fetchall()
    assert [row[0] for row in rows] == ["uncommitted", "committed"]
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM ledger_entry").fetchone()[0] == 1


def test_posting_conflict_is_l4_and_stops_later_initialization_records(
        conn, tmp_path, course_registry, monkeypatch):
    import bookkeeper.services.initialization as service
    from bookkeeper.services.posting import PostingConflictError

    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID |
| --- | --- | ---: | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 12.34 | CO-EDUCATION | expense | alipay | acc-1 | conflict-l4-1 |
| 2026-01-03 | 合成书店 | 23.45 | CO-EDUCATION | expense | alipay | acc-1 | conflict-l4-2 |
""")
    ids = [row[0] for row in conn.execute(
        "SELECT record_id FROM import_record WHERE document_id=? ORDER BY line_start",
        (staged["document_id"],)).fetchall()]
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=ids)
    batch_key = conn.execute(
        "SELECT init_batch_key FROM import_document WHERE document_id=?",
        (staged["document_id"],)).fetchone()[0]
    service.prepare_initialization_batch(
        conn, course_registry, batch_key=batch_key,
        document_id=staged["document_id"], record_ids=ids,
        preview_hash=preview["preview_hash"], profile=Profile.COURSE, confirm_amounts=True)

    def fail_posting(*args, **kwargs):
        raise PostingConflictError("injected_import_posting_conflict")

    monkeypatch.setattr(service, "post_ready_events", fail_posting)
    result = service.run_initialization_batch(conn, batch_key, course_registry)

    assert result["result"] == "failed"
    assert result["l4"]["error_code"] == "PostingConflictError"
    assert conn.execute("SELECT COUNT(*) FROM economic_event").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM exception_record WHERE level='L4'"
        " AND error_code='PostingConflictError'").fetchone()[0] == 1


def test_commit_refs_include_ledger_and_refund_allocation(
        conn, tmp_path, course_registry):
    staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID | 订单号 |
| --- | --- | ---: | --- | --- | --- | --- | --- | --- |
| 2026-01-02 | 合成书店 | 20.00 | CO-EDUCATION | expense | alipay | acc-1 | refs-pay-1 | refs-order-1 |
""")
    original = conn.execute(
        "SELECT * FROM import_record WHERE document_id=?",
        (staged["document_id"],)).fetchone()
    preview = preview_import(
        conn, document_id=staged["document_id"], record_ids=[original["record_id"]])
    commit_import(
        conn, course_registry, document_id=staged["document_id"],
        record_ids=[original["record_id"]], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)
    original_refs = json.loads(conn.execute(
        "SELECT commit_refs FROM import_record WHERE record_id=?",
        (original["record_id"],)).fetchone()[0])
    entry_id = conn.execute("SELECT entry_id FROM ledger_entry").fetchone()[0]
    assert original_refs["ledger_entry_ids"] == [entry_id]

    refund_staged = _stage_transactions(conn, tmp_path, """<!-- import-type: transaction -->
| 日期 | 商户 | 金额 | 分类 | 方向 | 平台 | 账户 | 交易ID | 订单号 |
| --- | --- | ---: | --- | --- | --- | --- | --- | --- |
| 2026-01-03 | 合成书店 | 5.00 | CO-EDUCATION | refund | alipay | acc-1 | refs-refund-1 | refs-order-1 |
""")
    refund = conn.execute(
        "SELECT * FROM import_record WHERE document_id=? ORDER BY rowid DESC",
        (refund_staged["document_id"],)).fetchone()
    preview = preview_import(
        conn, document_id=refund_staged["document_id"],
        record_ids=[refund["record_id"]])
    commit_import(
        conn, course_registry, document_id=refund_staged["document_id"],
        record_ids=[refund["record_id"]], preview_hash=preview["preview_hash"],
        profile=Profile.COURSE, confirm_amounts=True)
    refs = json.loads(conn.execute(
        "SELECT commit_refs FROM import_record WHERE record_id=?",
        (refund["record_id"],)).fetchone()[0])
    allocation = conn.execute("SELECT * FROM refund_allocation").fetchone()
    assert allocation["allocated_amount_minor"] == 500
    assert refs["refund_allocation_id"] == allocation["allocation_id"]
    assert refs["ledger_entry_ids"] == [allocation["ledger_entry_id"]]
