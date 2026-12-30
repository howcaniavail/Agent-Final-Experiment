"""字段字典 ↔ SQLite Schema 符合性（路线 b 防漂移）。"""
import sqlite3

import pytest

from bookkeeper.storage.conformance import check_conformance


def test_dictionary_schema_conformance(conn):
    check_conformance(conn)  # 任何漂移抛 ConformanceError


def test_unknown_amount_allows_null_recognition_basis(conn):
    """ANNUAL-003 契约：无金额证据事项 recognition_basis 可为 NULL。"""
    conn.execute(
        "INSERT INTO economic_event (event_id, event_type, business_time,"
        " amount_minor, currency, amount_status, recognition_basis,"
        " consumption_kind, match_status, personal_consumption_confirmed,"
        " paid_amount_confirmed, duplicate_status, classification_status,"
        " category_id, status, origin_period)"
        " VALUES ('evt-x','consumption','2026-06-01T00:00:00+08:00',"
        " NULL,'CNY','unknown',NULL,'ordinary_consumption','unmatched',"
        " 1,0,'confirmed_not_duplicate','unclassified',NULL,"
        " 'deferred_unposted','2026-06')"
    )
    row = conn.execute(
        "SELECT amount_minor, recognition_basis FROM economic_event"
        " WHERE event_id='evt-x'"
    ).fetchone()
    assert row["amount_minor"] is None
    assert row["recognition_basis"] is None


def test_ledger_entry_rejects_unknown_amount_status(conn):
    """分录仅允许 confirmed/estimated。"""
    conn.execute(
        "INSERT INTO economic_event (event_id, event_type, business_time,"
        " amount_minor, currency, amount_status, recognition_basis,"
        " consumption_kind, match_status, personal_consumption_confirmed,"
        " paid_amount_confirmed, duplicate_status, classification_status,"
        " category_id, status, origin_period)"
        " VALUES ('evt-y','consumption','2026-06-01T00:00:00+08:00',"
        " 100,'CNY','confirmed','platform_detail','ordinary_consumption',"
        " 'unmatched',1,1,'confirmed_not_duplicate','unclassified',NULL,"
        " 'ready_to_post','2026-06')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO ledger_entry (entry_id, event_id, entry_type,"
            " amount_minor, currency, accounting_period, posted_at,"
            " amount_status, rule_version, adjustment_version,"
            " posting_key) VALUES ('ent-y','evt-y','expense',100,'CNY',"
            " '2026-06','2026-06-01T00:00:00+08:00','unknown','1.0',0,"
            " 'evt-y:expense:2026-06:0')"
        )
