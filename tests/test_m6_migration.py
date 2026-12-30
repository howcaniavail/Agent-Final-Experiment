"""M6C：0005 全新迁移、重入与 0001—0004 旧库升级探针。"""
from __future__ import annotations

import importlib
import shutil

from conftest import inject
from bookkeeper.storage import connect, migrate

MIGRATIONS_DIR = importlib.import_module(
    "bookkeeper.storage.migrate").MIGRATIONS_DIR
M6_TABLES = {
    "visual_asset", "visual_attempt", "visual_pair", "import_document",
    "import_record", "imported_rule", "initialization_baseline",
}


def test_fresh_migrate_and_rerun_create_exactly_the_m6_tables(tmp_path):
    conn = connect(tmp_path / "fresh.db")
    try:
        assert migrate(conn) == [1, 2, 3, 4, 5]
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert M6_TABLES <= tables
        assert migrate(conn) == []
        assert [row[0] for row in conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version")] \
            == [1, 2, 3, 4, 5]
    finally:
        conn.close()


def test_v4_database_upgrade_preserves_observation_and_identity(tmp_path):
    old_dir = tmp_path / "v4-migrations"
    old_dir.mkdir()
    for version in range(1, 5):
        matches = list(MIGRATIONS_DIR.glob(f"{version:04d}_*.sql"))
        assert len(matches) == 1
        shutil.copy(matches[0], old_dir / matches[0].name)
    conn = connect(tmp_path / "upgrade.db")
    try:
        assert migrate(conn, migrations_dir=old_dir) == [1, 2, 3, 4]
        observation_id = inject(
            conn, record_id="legacy-before-m6", normalized={
                "merchant": "旧书店", "paid_amount_minor": 1234,
            })
        before = tuple(conn.execute(
            "SELECT * FROM observation WHERE observation_id=?",
            (observation_id,)).fetchone())
        identity_key = conn.execute(
            "SELECT identity_key FROM observation WHERE observation_id=?",
            (observation_id,)).fetchone()[0]

        assert migrate(conn) == [5]

        after = tuple(conn.execute(
            "SELECT * FROM observation WHERE observation_id=?",
            (observation_id,)).fetchone())
        assert after == before
        assert conn.execute(
            "SELECT identity_key FROM observation WHERE observation_id=?",
            (observation_id,)).fetchone()[0] == identity_key
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert M6_TABLES <= tables
        assert migrate(conn) == []
        assert [row[0] for row in conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version")] \
            == [1, 2, 3, 4, 5]
    finally:
        conn.close()
