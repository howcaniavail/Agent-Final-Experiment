"""本机文件锁（M2）：flock ＋ 审计。

互斥资源：同一支付账户采集、同一消费平台账户采集、同一周期封存。
进程崩溃后由操作系统释放锁，不需要清理锁表僵尸记录。
数据库唯一约束（batch_key/local_uuid/观察身份/posting_key）仍是
最终正确性保障；锁只是执行互斥。
"""
from __future__ import annotations

import fcntl
import os
import sqlite3
import time
from pathlib import Path

from bookkeeper.services.helpers import audit, new_id


class LockBusy(Exception):
    pass


class FileLock:
    def __init__(self, lock_dir: str | Path, name: str) -> None:
        self.lock_dir = Path(lock_dir)
        self.name = name
        self._fh = None
        self.holder = new_id("lock")

    def acquire(self, conn: sqlite3.Connection | None = None,
                blocking: bool = False, timeout: float = 0) -> bool:
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        path = self.lock_dir / f"{self.name}.lock"
        self._fh = open(path, "a+")
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(self._fh.fileno(), flags)
                break
            except BlockingIOError:
                if not blocking or time.monotonic() >= deadline:
                    self._fh.close()
                    self._fh = None
                    if conn is not None:
                        audit(conn, action="lock", result="busy",
                              decision=f'{{"resource": "{self.name}"}}')
                    return False
                time.sleep(0.05)
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(f"holder={self.holder} pid={os.getpid()}\n")
        self._fh.flush()
        if conn is not None:
            audit(conn, action="lock", result="acquired",
                  decision=f'{{"resource": "{self.name}", '
                           f'"holder": "{self.holder}"}}')
        return True

    def release(self, conn: sqlite3.Connection | None = None) -> None:
        if self._fh is not None:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            self._fh.close()
            self._fh = None
            if conn is not None:
                audit(conn, action="lock", result="released",
                      decision=f'{{"resource": "{self.name}"}}')

    def __enter__(self) -> "FileLock":
        if not self.acquire():
            raise LockBusy(self.name)
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def collect_lock_name(source_id: str, account_id: str) -> str:
    return f"collect-{source_id}-{account_id}"


def seal_lock_name(period: str) -> str:
    return f"seal-{period}"
