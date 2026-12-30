"""SQLite 连接：外键、busy_timeout、WAL（开发计划 v2.0 §3.2）。"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

_MIGRATE_LOCK_TIMEOUT_SECONDS = 10


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    if path.name != ":memory:":
        # WAL 切换需要写锁，多进程冷启动时重试
        for attempt in range(20):
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError:
                if attempt == 19:
                    raise
                time.sleep(0.1)
    return conn


def open_database(path: str | Path) -> sqlite3.Connection:
    """连接并完成迁移；迁移用文件锁序列化，未获锁则关连接并抛 LockBusy。"""
    from bookkeeper.services.locks import FileLock, LockBusy
    from bookkeeper.storage.migrate import migrate

    conn = connect(path)
    lock = FileLock(Path(path).parent / "locks", "migrate")
    try:
        acquired = lock.acquire(blocking=True,
                                timeout=_MIGRATE_LOCK_TIMEOUT_SECONDS)
        if not acquired:
            raise LockBusy(f"数据库迁移锁繁忙: {Path(path).name}")
        migrate(conn)
    except Exception:
        lock.release()
        conn.close()
        raise
    else:
        lock.release()
        return conn
