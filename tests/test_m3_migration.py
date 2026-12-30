"""M3-A：0003 迁移与 observation 重建（M3 实施设计 §4.0、§4.2）。

- 含既有观察（含无稳定 ID）的库迁移后 identity_key 重算一致、
  行数/观察 ID/关联完整；
- 迁移注入失败 → 整体回滚，原表原数据可用，备份文件存在；
- 重建残留（observation_new）存在时重跑幂等。
"""
from __future__ import annotations

import importlib
import shutil

import pytest

from bookkeeper.storage import connect, migrate
from bookkeeper.services.structuring import compute_identity_key

migrate_module = importlib.import_module("bookkeeper.storage.migrate")
MIGRATIONS_DIR = migrate_module.MIGRATIONS_DIR


def _v2_db(tmp_path, name="t.db"):
    """建立只应用 0001/0002 的数据库（旧 observation 表结构）。"""
    db = tmp_path / name
    conn = connect(db)
    v2dir = tmp_path / "v2migrations"
    v2dir.mkdir(exist_ok=True)
    for f in ("0001_init.sql", "0002_m2.sql"):
        shutil.copy(MIGRATIONS_DIR / f, v2dir / f)
    migrate(conn, migrations_dir=v2dir)
    return conn, db


def _seed_observations(conn):
    conn.execute(
        "INSERT INTO evidence (evidence_id, source_id, source_type,"
        " content_hash, file_ref, captured_at, parser_version)"
        " VALUES ('evi-1','taobao','taobao_order','h','f.json',"
        " '2026-12-10T00:00:00+08:00','mock-taobao-order-1.0')")
    # 有稳定 ID 的观察
    conn.execute(
        "INSERT INTO observation (observation_id, record_type, platform,"
        " account, platform_record_id, raw_location,"
        " observation_fingerprint, raw_fields, normalized_fields,"
        " field_confidence, evidence_ref, parse_warnings)"
        " VALUES ('obs-1','order','taobao','acc-1','order-1','records[0]',"
        " 'fp1','{}','{}','{}','evi-1','[]')")
    # 无稳定 ID 的观察（旧约束对 NULL 不去重）
    conn.execute(
        "INSERT INTO observation (observation_id, record_type, platform,"
        " account, platform_record_id, raw_location,"
        " observation_fingerprint, raw_fields, normalized_fields,"
        " field_confidence, evidence_ref, parse_warnings)"
        " VALUES ('obs-2','order','taobao','acc-1',NULL,'records[1]',"
        " 'fp2','{}','{}','{}','evi-1','[]')")
    conn.execute(
        "INSERT INTO observation (observation_id, record_type, platform,"
        " account, platform_record_id, raw_location,"
        " observation_fingerprint, raw_fields, normalized_fields,"
        " field_confidence, evidence_ref, parse_warnings)"
        " VALUES ('obs-3','order','taobao','acc-1',NULL,'records[2]',"
        " 'fp3','{}','{}','{}','evi-1','[]')")
    # 事项与关联（验证关联完整性）
    conn.execute(
        "INSERT INTO economic_event (event_id, event_type, business_time,"
        " amount_minor, currency, amount_status, consumption_kind,"
        " match_status, personal_consumption_confirmed,"
        " paid_amount_confirmed, duplicate_status, classification_status,"
        " status, origin_period)"
        " VALUES ('evt-1','consumption','2026-12-10T10:00:00+08:00',5000,"
        " 'CNY','confirmed','ordinary_consumption','unmatched',1,1,"
        " 'confirmed_not_duplicate','unclassified','candidate','2026-12')")
    conn.execute(
        "INSERT INTO event_observation (event_id, observation_id)"
        " VALUES ('evt-1','obs-1')")


def test_migration_recomputes_identity_consistently(tmp_path):
    conn, _db = _v2_db(tmp_path)
    _seed_observations(conn)
    applied = migrate(conn)
    assert applied == [3, 4, 5]

    rows = conn.execute(
        "SELECT * FROM observation ORDER BY observation_id").fetchall()
    assert [r["observation_id"] for r in rows] == ["obs-1", "obs-2", "obs-3"]
    for row in rows:
        expected = compute_identity_key(
            row["platform"], row["account"], row["record_type"],
            row["platform_record_id"], evidence_ref=row["evidence_ref"],
            raw_location=row["raw_location"])
        assert row["identity_key"] == expected
    # 无稳定 ID 两条观察身份不同（不再被静默合并）
    keys = [r["identity_key"] for r in rows]
    assert len(set(keys)) == 3
    # 旧唯一约束已移除：PRAGMA 校验表结构无旧 UNIQUE
    indexes = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='index'"
        " AND tbl_name='observation'").fetchall()
    auto_unique = [i for i in indexes
                   if i["sql"] is None or "platform_record_id" in (
                       i["sql"] or "")]
    # 仅 identity_key 唯一索引/约束
    uniques = conn.execute(
        "PRAGMA index_list('observation')").fetchall()
    unique_defs = []
    for u in uniques:
        if u[2]:  # unique
            cols = conn.execute(
                f"PRAGMA index_info('{u[1]}')").fetchall()
            unique_defs.append(tuple(c[2] for c in cols))
    assert ("identity_key",) in unique_defs
    assert not any("platform_record_id" in cols for cols in unique_defs)
    # 关联完整性
    link = conn.execute(
        "SELECT observation_id FROM event_observation"
        " WHERE event_id='evt-1'").fetchone()
    assert link["observation_id"] == "obs-1"
    # parse_run 表已建立
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE name='parse_run'"
    ).fetchone() is not None
    conn.close()


def test_migration_failure_rolls_back_with_backup(tmp_path, monkeypatch):
    conn, db = _v2_db(tmp_path)
    _seed_observations(conn)

    def bad_hook(c):
        c.execute("DROP TABLE IF EXISTS observation_new")
        c.execute("CREATE TABLE observation_new (junk TEXT)")
        c.execute("INSERT INTO observation_new VALUES ('x')")
        raise RuntimeError("injected migration failure")

    original_hook = migrate_module.PY_MIGRATIONS[3]
    monkeypatch.setitem(migrate_module.PY_MIGRATIONS, 3, bad_hook)
    with pytest.raises(RuntimeError, match="injected"):
        migrate(conn)
    monkeypatch.setitem(migrate_module.PY_MIGRATIONS, 3, original_hook)

    # 原表原数据可用，未登记版本
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 3
    cols = {r[1] for r in conn.execute("PRAGMA table_info('observation')")}
    assert "identity_key" not in cols
    assert 3 not in {r[0] for r in conn.execute(
        "SELECT version FROM schema_migrations")}
    # 备份文件存在
    assert (tmp_path / "t.db.bak-pre-v3").exists()
    # 回滚后可用正确钩子重跑成功
    applied = migrate(conn)
    assert applied == [3, 4, 5]
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 3
    conn.close()


def test_migration_rerun_cleans_rebuild_residue(tmp_path):
    conn, _db = _v2_db(tmp_path)
    _seed_observations(conn)
    # 模拟上次重建崩溃留下的残留表
    conn.execute("CREATE TABLE observation_new (junk TEXT)")
    applied = migrate(conn)
    assert applied == [3, 4, 5]
    assert conn.execute(
        "SELECT COUNT(*) c FROM observation").fetchone()["c"] == 3
    # 再次执行：无操作
    assert migrate(conn) == []
    conn.close()
