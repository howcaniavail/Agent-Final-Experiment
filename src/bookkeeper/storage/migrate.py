"""版本化迁移执行器（路线 b：手写迁移脚本）。

M1-005：迁移 DDL 与版本登记在同一事务，崩溃不会留下
"结构已变更但版本未登记"的中间状态。

M3（实施设计 0.10 §4.0；M3-005 澄清实际语义）：
- bk_sha256：受控 SQL 函数（deterministic），仅供迁移脚本使用；
- PY_MIGRATIONS：按版本的 Python 数据迁移钩子，在 DDL 之后、版本登记
  之前与校验同一事务执行；含钩子的版本在文件库上先做 SQLite 备份；
- 实际语义（非“任一阶段失败整体回滚”）：DDL 阶段独立提交并持久化，
  数据重建与版本登记在同一事务内失败即回滚；版本未登记则整体可
  重入（DDL 必须 IF NOT EXISTS，钩子先清残留），重跑幂等收敛。
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Callable

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

# 版本号 → 数据迁移钩子（DDL 之后在同事务内执行，含一致性校验）
PY_MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {}

# 版本号 → DDL 之前的只读预检；任何冲突都必须在结构变更前停止。
PRE_MIGRATIONS: dict[int, Callable[[sqlite3.Connection], None]] = {}

# 含表重建、迁移前需要 SQLite 备份的版本
REBUILD_VERSIONS: set[int] = set()


def _bk_sha256(text: str | None) -> str | None:
    """受控 SHA-256 SQL 函数；仅迁移脚本使用，不进入业务代码路径。"""
    if text is None:
        return None
    return hashlib.sha256(text.encode()).hexdigest()


def _database_file(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("PRAGMA database_list").fetchone()
    path = row[2] if not isinstance(row, sqlite3.Row) else row["file"]
    return path or None


def _backup_database(conn: sqlite3.Connection, version: int) -> str | None:
    """文件型数据库迁移前备份（SQLite 备份 API）；内存库跳过。"""
    path = _database_file(conn)
    if not path:
        return None
    dest = f"{path}.bak-pre-v{version}"
    target = sqlite3.connect(dest)
    try:
        conn.backup(target)
    finally:
        target.close()
    return dest


def migrate(conn: sqlite3.Connection,
            migrations_dir: Path | None = None) -> list[int]:
    """按版本顺序应用未执行的迁移，返回本次应用的版本列表。"""
    conn.create_function("bk_sha256", 1, _bk_sha256, deterministic=True)
    directory = migrations_dir or MIGRATIONS_DIR
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    if 5 in applied:
        # 0005 关卡内补充执行权字段：已登记开发库也必须可重入升级。
        _ensure_0005_execution_columns(conn)
    done = []
    for path in sorted(directory.glob("*.sql")):
        version = int(path.name.split("_")[0])
        if version in applied:
            continue
        sql = path.read_text(encoding="utf-8")
        precheck = PRE_MIGRATIONS.get(version)
        if precheck is not None:
            # 只读预检必须先于任何 0004 DDL；冲突消息逐项列出，绝不猜测
            # 已离开 posted 稳态的历史分录分类或认定依据。
            precheck(conn)
        if version == 4:
            # SQLite ALTER ADD COLUMN 没有 IF NOT EXISTS：按 PRAGMA 条件
            # 补列并从本次脚本移除对应语句，保证 Python hook 失败后重入。
            sql = _prepare_0004_columns(conn, sql)
        if version == 5:
            _ensure_0005_execution_columns(conn)
        hook = PY_MIGRATIONS.get(version)
        if hook is None:
            # executescript 会先提交挂起事务；DDL 与版本登记同事务，
            # 任一失败整体回滚，可安全重入
            try:
                conn.executescript(
                    "BEGIN;\n"
                    f"{sql}\n"
                    "INSERT INTO schema_migrations (version, applied_at) "
                    f"VALUES ({version}, datetime('now'));\n"
                    "COMMIT;"
                )
            except Exception:
                conn.execute("ROLLBACK")
                raise
        else:
            if version in REBUILD_VERSIONS:
                _backup_database(conn, version)
            # DDL 阶段独立提交；0003 靠 IF NOT EXISTS，0004 已在上方
            # 按 PRAGMA 条件补列，均可在 hook 失败后重入。
            conn.executescript(f"BEGIN;\n{sql}\nCOMMIT;")
            conn.execute("PRAGMA foreign_keys=OFF")
            try:
                conn.execute("BEGIN")
                hook(conn)
                violations = conn.execute(
                    "PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise RuntimeError(
                        f"foreign_key_check 失败: "
                        f"{[tuple(v) for v in violations[:3]]}")
                conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) "
                    "VALUES (?, datetime('now'))", (version,))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.execute("PRAGMA foreign_keys=ON")
        done.append(version)
    return done


# ---------------- 0005：M6A 执行权字段的关卡内可重入修正 ----------------

def _ensure_0005_execution_columns(conn: sqlite3.Connection) -> None:
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    if "visual_attempt" not in tables:
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(visual_attempt)")}
    for name, declaration in (
            ("execution_token", "execution_token TEXT"),
            ("lease_until", "lease_until TEXT")):
        if name not in columns:
            conn.execute(f"ALTER TABLE visual_attempt ADD COLUMN {declaration}")


# ---------------- 0003：observation 安全重建（M3 实施设计 §4.2） ----------------

_OBSERVATION_COLUMNS = [
    "observation_id", "record_type", "platform", "account",
    "platform_record_id", "raw_location", "observation_fingerprint",
    "raw_fields", "normalized_fields", "field_confidence",
    "evidence_ref", "parse_warnings", "capture_id",
]


def _migrate_0003_observation(conn: sqlite3.Connection) -> None:
    """重建 observation：删除旧 UNIQUE(platform, account,
    platform_record_id)，只保留 identity_key 唯一性。

    确定性复制＋身份回填＋全部一致性校验在同事务内完成；
    任一校验失败抛错回滚，崩溃后重跑幂等（先清 observation_new 残留）。
    """
    from bookkeeper.services.structuring import compute_identity_key

    conn.execute("DROP TABLE IF EXISTS observation_new")
    conn.execute(
        """
        CREATE TABLE observation_new (
            observation_id   TEXT PRIMARY KEY,
            record_type      TEXT NOT NULL,
            platform         TEXT NOT NULL,
            account          TEXT NOT NULL,
            platform_record_id TEXT,
            raw_location     TEXT,
            observation_fingerprint TEXT NOT NULL,
            raw_fields       TEXT NOT NULL,
            normalized_fields TEXT NOT NULL,
            field_confidence TEXT NOT NULL,
            evidence_ref     TEXT NOT NULL REFERENCES evidence(evidence_id),
            parse_warnings   TEXT NOT NULL,
            capture_id       TEXT REFERENCES capture_record(capture_id),
            identity_key     TEXT NOT NULL UNIQUE
        )
        """
    )
    rows = conn.execute("SELECT * FROM observation").fetchall()
    cols = ", ".join(_OBSERVATION_COLUMNS)
    placeholders = ", ".join("?" for _ in _OBSERVATION_COLUMNS) + ", ?"
    for row in rows:
        identity_key = compute_identity_key(
            row["platform"], row["account"], row["record_type"],
            row["platform_record_id"],
            evidence_ref=row["evidence_ref"],
            raw_location=row["raw_location"])
        conn.execute(
            f"INSERT INTO observation_new ({cols}, identity_key)"
            f" VALUES ({placeholders})",
            tuple(row[c] for c in _OBSERVATION_COLUMNS) + (identity_key,),
        )

    # 一致性校验（任一失败即抛错回滚）
    new_rows = conn.execute("SELECT * FROM observation_new").fetchall()
    if len(new_rows) != len(rows):
        raise RuntimeError(
            f"observation 重建行数不一致: {len(rows)} -> {len(new_rows)}")
    if {r["observation_id"] for r in new_rows} != {
            r["observation_id"] for r in rows}:
        raise RuntimeError("observation 重建后 observation_id 集合不一致")
    for row in new_rows:
        recomputed = compute_identity_key(
            row["platform"], row["account"], row["record_type"],
            row["platform_record_id"],
            evidence_ref=row["evidence_ref"],
            raw_location=row["raw_location"])
        if recomputed != row["identity_key"]:
            raise RuntimeError(
                f"identity_key 重算不一致: {row['observation_id']}")
    dangling = conn.execute(
        "SELECT COUNT(*) c FROM event_observation"
        " WHERE observation_id NOT IN"
        " (SELECT observation_id FROM observation_new)").fetchone()["c"]
    if dangling:
        raise RuntimeError(
            f"event_observation 存在悬空观察引用: {dangling}")

    conn.execute("DROP TABLE observation")
    conn.execute("ALTER TABLE observation_new RENAME TO observation")


PY_MIGRATIONS[3] = _migrate_0003_observation
REBUILD_VERSIONS.add(3)


# ---------------- 0004：M5A 历史稳态预检与投影回填 ----------------

def _prepare_0004_columns(conn: sqlite3.Connection, sql: str) -> str:
    """按 PRAGMA 条件补列，使 0004 DDL 持久化／hook 回滚后可重入。

    预检已在调用方先完成；这里只处理 SQLite 不支持 IF NOT EXISTS 的
    ADD COLUMN。其余 0004 DDL 和版本登记仍走原迁移事务。
    """
    statements = (
        (
            "ledger_entry", "origin_period", "origin_period TEXT",
            "ALTER TABLE ledger_entry ADD COLUMN origin_period TEXT;\n",
        ),
        (
            "ledger_entry", "category_id", "category_id TEXT",
            "ALTER TABLE ledger_entry ADD COLUMN category_id TEXT;\n",
        ),
        (
            "ledger_entry", "recognition_basis", "recognition_basis TEXT",
            "ALTER TABLE ledger_entry ADD COLUMN recognition_basis TEXT;\n",
        ),
        (
            "refund_allocation", "ledger_entry_id",
            "ledger_entry_id TEXT REFERENCES ledger_entry(entry_id)",
            "ALTER TABLE refund_allocation ADD COLUMN ledger_entry_id TEXT\n"
            "    REFERENCES ledger_entry(entry_id);\n",
        ),
    )
    for table, column, declaration, statement in statements:
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {declaration}")
        if statement not in sql:
            raise RuntimeError(f"0004 条件补列语句与迁移文件不一致: {column}")
        sql = sql.replace(statement, "", 1)
    return sql


def _preflight_0004(conn: sqlite3.Connection) -> None:
    """0004 DDL 前只读核验所有历史分录的可恢复投影。

    M4 曾允许 posted→ready，因此“原分录仍在而事项已离开 posted”不能
    用当前事项分类回填。历史非 expense 或非零版本也没有可证明的 M5
    语义，同样停止，不虚构跨期／重分类历史。
    """
    from bookkeeper.config import Profile
    from bookkeeper.services.rules import load_registry

    categories: set[str] = set()
    for profile in (Profile.COURSE, Profile.PERSONAL):
        registry = load_registry(profile)
        categories.update(registry.categories)
        categories.update(registry.reserved)
    recognition_values = {
        "platform_detail", "exported_bill", "payment_screenshot",
        "order_display", "stored_value_item_deduction", "user_specified",
        "annual_settlement",
    }
    rows = conn.execute(
        "SELECT le.entry_id,le.event_id,le.entry_type,le.accounting_period,"
        " le.adjustment_version,e.status,e.origin_period,e.category_id,"
        " e.recognition_basis FROM ledger_entry le"
        " JOIN economic_event e ON e.event_id=le.event_id"
        " ORDER BY le.entry_id"
    ).fetchall()
    conflicts: list[str] = []
    for row in rows:
        reasons: list[str] = []
        if row["entry_type"] != "expense" or row["adjustment_version"] != 0:
            reasons.append("历史分录不是可证明的 expense v0")
        if row["status"] != "posted":
            reasons.append(f"事项不在 posted 稳态: {row['status']}")
        if row["origin_period"] != row["accounting_period"]:
            reasons.append("原经济周期与历史入账周期不一致")
        if not row["category_id"] or row["category_id"] not in categories:
            reasons.append(f"原分类不可恢复或非法: {row['category_id']}")
        if row["recognition_basis"] not in recognition_values:
            reasons.append(
                f"认定依据不可恢复或非法: {row['recognition_basis']}")
        if reasons:
            conflicts.append(
                f"entry={row['entry_id']}, event={row['event_id']}: "
                + "；".join(reasons))
    if conflicts:
        raise RuntimeError(
            "0004 只读预检拒绝迁移（未执行新增列/表）：\n"
            + "\n".join(conflicts))


def _migrate_0004_projection(conn: sqlite3.Connection) -> None:
    """仅从通过预检的对应 economic_event 回填新增投影列。"""
    conn.execute(
        "UPDATE ledger_entry SET"
        " origin_period=(SELECT e.origin_period FROM economic_event e"
        "  WHERE e.event_id=ledger_entry.event_id),"
        " category_id=(SELECT e.category_id FROM economic_event e"
        "  WHERE e.event_id=ledger_entry.event_id),"
        " recognition_basis=(SELECT e.recognition_basis FROM economic_event e"
        "  WHERE e.event_id=ledger_entry.event_id)"
    )
    unresolved = conn.execute(
        "SELECT entry_id FROM ledger_entry WHERE origin_period IS NULL"
        " OR category_id IS NULL OR recognition_basis IS NULL"
    ).fetchall()
    if unresolved:
        raise RuntimeError(
            "0004 回填后仍有不可恢复投影: "
            + ",".join(r["entry_id"] for r in unresolved))


PRE_MIGRATIONS[4] = _preflight_0004
PY_MIGRATIONS[4] = _migrate_0004_projection
