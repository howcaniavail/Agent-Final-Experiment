"""原始证据存储（M2）。

落盘协议（双文件）：
    同目录临时文件（内容 + meta）→ flush/fsync → 计算并核对 SHA-256
    → 原子 rename（内容 <content_hash>.<ext>，meta <capture_id>.meta.json）
    → fsync 父目录 → 在 SQLite 事务中登记 evidence 索引

不可变强度（已确认口径）：只追加、无修改 API、重算 SHA-256 校验；
内容文件按内容寻址可共享，meta 文件每次采集独立命名，不得覆盖。

孤儿恢复：只用已持久化的 meta 与 CaptureRecord 信息；
元数据不足、文件缺失或不一致 → L4，不编造任何字段。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services.helpers import audit, new_id, record_exception

_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9_-]+$")
_ALLOWED_EXT = {"json", "txt", "png", "jpg", "csv", "md"}


class EvidenceIntegrityError(Exception):
    """L4 证据完整性异常。"""


def _check_component(value: str, what: str) -> None:
    if not _SAFE_COMPONENT.match(value):
        raise ValueError(f"非法路径成分 ({what}): {value!r}")


def _local_evidence_id(local_key: str, content_hash: str) -> str:
    """本地证据的确定性身份；首次生成与所有恢复路径共用。"""
    basis = f"{local_key}|{content_hash}".encode("utf-8")
    return "evi-local-" + hashlib.sha256(basis).hexdigest()[:32]


class EvidenceStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _dir_for(self, source_id: str, period: str) -> Path:
        _check_component(source_id, "source_id")
        if not re.match(r"^\d{4}-\d{2}$", period):
            raise ValueError(f"非法证据周期目录: {period!r}")
        return self.root / source_id / period

    def save(
        self,
        conn: sqlite3.Connection,
        *,
        capture_id: str,
        source_id: str,
        account_id: str,
        batch_key: str,
        range_start: str,
        range_end: str,
        parser_version: str,
        raw_bytes: bytes,
        ext: str = "json",
        supplement_reason: str | None = None,
    ) -> str:
        """原子落盘并登记证据索引，返回 evidence_id。

        调用方负责把本函数纳入自己的 SQLite 事务边界
        （索引、游标、缺口、状态在同一事务；文件落盘不在事务内）。
        """
        if ext not in _ALLOWED_EXT:
            raise ValueError(f"非法证据扩展名: {ext!r}")
        period = range_start[:7]
        directory = self._dir_for(source_id, period)
        directory.mkdir(parents=True, exist_ok=True)

        content_hash = hashlib.sha256(raw_bytes).hexdigest()

        # 恢复性复用（M2-004）：同一 capture 的 meta 已存在时，
        # 核对一致后复用已保存证据，不生成新 evidence_id、不改写文件
        meta_path = directory / f"{capture_id}.meta.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            content_path = directory / meta["content_file"]
            if not content_path.exists():
                raise EvidenceIntegrityError(
                    f"meta 存在但内容文件缺失: {meta_path.name}")
            if hashlib.sha256(
                    content_path.read_bytes()).hexdigest() != meta["content_hash"]:
                raise EvidenceIntegrityError(
                    f"已保存证据哈希不符: {meta_path.name}")
            if meta["content_hash"] != content_hash:
                raise EvidenceIntegrityError(
                    "恢复时原始响应与已保存证据不一致: "
                    f"capture_id={capture_id}")
            row = conn.execute(
                "SELECT evidence_id FROM evidence WHERE evidence_id=?",
                (meta["evidence_id"],)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO evidence (evidence_id, source_id,"
                    " source_type, content_hash, file_ref, captured_at,"
                    " parser_version, supplement_reason)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (meta["evidence_id"], meta["source_id"],
                     "adapter_capture", meta["content_hash"],
                     str(content_path.relative_to(self.root)),
                     meta["captured_at"], meta["parser_version"],
                     meta.get("supplement_reason")),
                )
            audit(conn, action="save_evidence",
                  result="resume_reuse", evidence_id=meta["evidence_id"])
            return meta["evidence_id"]

        evidence_id = new_id("evi")
        captured_at = iso(now())

        # 1. 内容临时文件 → fsync → 哈希核对 → rename（内容寻址，可共享）
        tmp_content = directory / f".tmp-{capture_id}.content"
        with open(tmp_content, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        if hashlib.sha256(tmp_content.read_bytes()).hexdigest() != content_hash:
            raise EvidenceIntegrityError("写盘后哈希核对失败")
        content_path = directory / f"{content_hash}.{ext}"
        if not content_path.exists():
            os.replace(tmp_content, content_path)
        else:
            # 共享前必须重新验证已有内容文件哈希（M2-008）
            if hashlib.sha256(
                    content_path.read_bytes()).hexdigest() != content_hash:
                raise EvidenceIntegrityError(
                    f"共享内容文件哈希不符: {content_path.name}")
            tmp_content.unlink()  # 同内容已存在且校验一致：共享

        # 2. meta 临时文件 → fsync → rename（每次采集独立命名）
        meta = {
            "evidence_id": evidence_id,
            "capture_id": capture_id,
            "source_id": source_id,
            "account_id": account_id,
            "batch_key": batch_key,
            "requested_range_start": range_start,
            "requested_range_end": range_end,
            "parser_version": parser_version,
            "captured_at": captured_at,
            "content_hash": content_hash,
            "content_file": content_path.name,
            "supplement_reason": supplement_reason,
        }
        tmp_meta = directory / f".tmp-{capture_id}.meta"
        with open(tmp_meta, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        meta_path = directory / f"{capture_id}.meta.json"
        if meta_path.exists():
            raise EvidenceIntegrityError(
                f"meta 文件已存在，拒绝覆盖: {meta_path.name}"
            )
        os.replace(tmp_meta, meta_path)

        # 3. fsync 父目录
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

        # 4. SQLite 事务登记证据索引（由调用方事务承载）
        conn.execute(
            "INSERT INTO evidence (evidence_id, source_id, source_type,"
            " content_hash, file_ref, captured_at, parser_version,"
            " supplement_reason) VALUES (?,?,?,?,?,?,?,?)",
            (evidence_id, source_id, "adapter_capture", content_hash,
             str(content_path.relative_to(self.root)), captured_at,
             parser_version, supplement_reason),
        )
        audit(conn, action="save_evidence", result="created",
              evidence_id=evidence_id)
        return evidence_id

    # ---------------- M6A local 证据与持久化父锚 ----------------

    def _local_parent(self, conn: sqlite3.Connection, meta: dict) -> sqlite3.Row:
        """local meta 不是信任锚；必须找到字段全一致的持久化父意图。"""
        meta_evidence_id = meta.get("evidence_id")
        if (meta_evidence_id is not None
                and meta_evidence_id != _local_evidence_id(
                    meta.get("local_key", ""), meta.get("content_hash", ""))):
            raise EvidenceIntegrityError(
                "local_parent_inconsistent: local evidence_id 确定性认证失败")
        if meta.get("source_type") == "screenshot":
            parent = conn.execute(
                "SELECT * FROM visual_asset WHERE asset_id=?",
                (meta.get("local_key"),),
            ).fetchone()
            expected = (
                parent is not None
                and parent["profile"] == meta.get("profile")
                and parent["source_id"] == meta.get("source_id")
                and parent["platform"] == meta.get("platform")
                and parent["account_id"] == meta.get("account_id")
                and parent["content_hash"] == meta.get("content_hash")
            )
            if not expected:
                raise EvidenceIntegrityError(
                    "local_parent_inconsistent: visual_asset 父意图缺失或字段冲突")
            return parent
        if meta.get("source_type") == "md_import":
            batch_key = meta.get("import_batch_key")
            parent = conn.execute(
                "SELECT * FROM batch WHERE batch_key=?", (batch_key,),
            ).fetchone()
            if (parent is None or parent["trigger_type"] != "initialization"
                    or not batch_key or batch_key not in meta.get("local_key", "")):
                raise EvidenceIntegrityError(
                    "local_parent_inconsistent: initialization batch 父意图缺失")
            try:
                staging = json.loads(parent["checkpoint"] or "{}")["m6_staging"]
            except (KeyError, TypeError, json.JSONDecodeError) as exc:
                raise EvidenceIntegrityError(
                    "local_parent_inconsistent: MD staging checkpoint 缺失") from exc
            bound_fields = ("source_id", "platform", "account_id", "profile",
                            "content_hash")
            if (any(staging.get(field) != meta.get(field) for field in bound_fields)
                    or staging.get("kind") != "markdown_staging_v1"
                    or meta.get("local_key")
                    != f"{batch_key}-{staging.get('document_id')}"):
                raise EvidenceIntegrityError(
                    "local_parent_inconsistent: MD staging 身份字段冲突")
            meta_evidence_id = meta.get("evidence_id")
            checkpoint_evidence_id = staging.get("evidence_id")
            document = conn.execute(
                "SELECT * FROM import_document WHERE document_id=?",
                (staging.get("document_id"),)).fetchone()
            # 文件已原子落盘而父事务回滚时，NULL 可从完整校验的原 meta
            # 恢复绑定；任何既有非空 checkpoint/document 均不得改指。
            evidence_bound = checkpoint_evidence_id in {
                None, meta_evidence_id}
            if meta_evidence_id is None:
                evidence_bound = evidence_bound and checkpoint_evidence_id is None
            if document is not None:
                document_fields = ("source_id", "platform", "account_id",
                                   "profile", "content_hash")
                evidence_bound = (
                    evidence_bound
                    and all(document[field] == meta.get(field)
                            for field in document_fields)
                    and document["init_batch_key"] == batch_key
                    and document["evidence_id"] == meta_evidence_id)
            if not evidence_bound:
                raise EvidenceIntegrityError(
                    "local_parent_inconsistent: MD document/evidence_id 绑定冲突")
            return parent
        raise EvidenceIntegrityError("local_parent_inconsistent: 非法 source_type")

    def _attach_local_parent(self, conn: sqlite3.Connection, meta: dict,
                             evidence_id: str, *, bind_md: bool = False) -> None:
        if bind_md and meta["source_type"] == "md_import":
            parent = conn.execute(
                "SELECT checkpoint FROM batch WHERE batch_key=?",
                (meta["import_batch_key"],)).fetchone()
            checkpoint = json.loads(parent["checkpoint"] or "{}")
            staging = checkpoint["m6_staging"]
            if staging.get("evidence_id") not in {None, evidence_id}:
                raise EvidenceIntegrityError(
                    "local_parent_inconsistent: MD checkpoint evidence 不得改指")
            staging["evidence_id"] = evidence_id
            conn.execute(
                "UPDATE batch SET checkpoint=? WHERE batch_key=?",
                (json.dumps(checkpoint, ensure_ascii=False),
                 meta["import_batch_key"]))
        parent = self._local_parent(conn, meta)
        if meta["source_type"] == "screenshot":
            canonical = parent["canonical_evidence_id"]
            if canonical is not None and canonical != evidence_id:
                raise EvidenceIntegrityError(
                    "canonical_evidence_repoint: canonical evidence 不得改指")
            if canonical is None:
                updated = conn.execute(
                    "UPDATE visual_asset SET canonical_evidence_id=?"
                    " WHERE asset_id=? AND canonical_evidence_id IS NULL",
                    (evidence_id, meta["local_key"]),
                )
                if updated.rowcount != 1:
                    raise EvidenceIntegrityError(
                        "canonical_evidence_repoint: 并发回填冲突")

    def _local_evidence_row(self, conn: sqlite3.Connection, meta: dict,
                            content_path: Path) -> sqlite3.Row | None:
        row = conn.execute(
            "SELECT * FROM evidence WHERE evidence_id=?",
            (meta["evidence_id"],),
        ).fetchone()
        if row is not None:
            expected = (
                row["source_id"], row["source_type"], row["content_hash"],
                row["file_ref"], row["captured_at"], row["parser_version"],
            )
            actual = (
                meta["source_id"], meta["source_type"], meta["content_hash"],
                str(content_path.relative_to(self.root)), meta["captured_at"],
                meta["parser_version"],
            )
            if expected != actual:
                raise EvidenceIntegrityError(
                    "local_meta_inconsistent: 已登记 evidence 字段冲突")
        return row

    def _insert_local_evidence(self, conn: sqlite3.Connection, meta: dict,
                               content_path: Path) -> None:
        if self._local_evidence_row(conn, meta, content_path) is None:
            conn.execute(
                "INSERT INTO evidence (evidence_id,source_id,source_type,"
                " content_hash,file_ref,captured_at,parser_version,"
                " supplement_reason) VALUES (?,?,?,?,?,?,?,NULL)",
                (meta["evidence_id"], meta["source_id"], meta["source_type"],
                 meta["content_hash"], str(content_path.relative_to(self.root)),
                 meta["captured_at"], meta["parser_version"]),
            )

    def _local_content_path(self, directory: Path, meta: dict) -> Path:
        name = meta.get("content_file")
        allowed = {"png", "jpg"} if meta.get("source_type") == "screenshot" \
            else {"md"}
        if (not isinstance(name, str) or Path(name).name != name
                or not name.startswith(meta.get("content_hash", "") + ".")
                or name.rsplit(".", 1)[-1] not in allowed):
            raise EvidenceIntegrityError(
                "local_meta_inconsistent: 非法 content_file 或路径穿越")
        return directory / name

    def save_local(self, conn: sqlite3.Connection, *, source_id: str,
                   platform: str, account_id: str, source_type: str,
                   profile: str, local_key: str, storage_period: str,
                   parser_version: str, import_batch_key: str | None,
                   raw_bytes: bytes, ext: str) -> str:
        """M6A 受控本地证据保存；索引周期绝不作为交易会计周期。

        文件协议与 capture 相同：临时文件＋fsync＋SHA-256＋原子 rename。
        screenshot 必须先有 visual_asset；MD 只接受 initialization batch 父锚，
        本阶段不实现 MD 文档登记业务。
        """
        if source_type not in {"screenshot", "md_import"}:
            raise ValueError(f"非法 local source_type: {source_type!r}")
        if source_type == "screenshot" and ext not in {"png", "jpg"}:
            raise ValueError("视觉证据仅允许 png/jpg")
        if source_type == "screenshot":
            # 只识别真实文件头；完整像素解码仍由 image_identity 受控处理，
            # 因而损坏的 PNG/JPEG 可作为 decode_failed 证据保留。
            try:
                with Image.open(io.BytesIO(raw_bytes)) as image:
                    detected = {"PNG": "png", "JPEG": "jpg"}.get(image.format)
            except (UnidentifiedImageError, OSError):
                detected = None
            if detected is not None and detected != ext:
                raise ValueError(
                    f"图片声明扩展名与真实格式不一致: {ext} != {detected}")
        if source_type == "md_import" and ext != "md":
            raise ValueError("MD 证据仅允许 md")
        if profile not in {"course", "personal"}:
            raise ValueError("非法 profile")
        _check_component(local_key, "local_key")
        _check_component(account_id, "account_id")
        directory = self._dir_for(source_id, storage_period)
        content_hash = hashlib.sha256(raw_bytes).hexdigest()
        base_meta = {
            "schema_version": "1.0", "storage_kind": "local",
            "source_id": source_id, "platform": platform,
            "account_id": account_id, "source_type": source_type,
            "profile": profile, "local_key": local_key,
            "import_batch_key": import_batch_key,
            "content_hash": content_hash, "parser_version": parser_version,
        }
        # 写文件前先验证父意图，避免无父文件被误当成可恢复证据。
        self._local_parent(conn, base_meta)
        directory.mkdir(parents=True, exist_ok=True)
        meta_path = directory / f"local-{local_key}.meta.json"
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            for key, value in base_meta.items():
                if meta.get(key) != value:
                    raise EvidenceIntegrityError(
                        f"local_meta_inconsistent: 字段 {key} 冲突")
            content_path = self._local_content_path(directory, meta)
            if not content_path.exists():
                raise EvidenceIntegrityError("content_missing")
            if hashlib.sha256(content_path.read_bytes()).hexdigest() != content_hash:
                raise EvidenceIntegrityError("hash_mismatch")
            self._local_parent(conn, meta)
            self._insert_local_evidence(conn, meta, content_path)
            self._attach_local_parent(
                conn, meta, meta["evidence_id"], bind_md=True)
            audit(conn, action="save_local_evidence", result="resume_reuse",
                  evidence_id=meta["evidence_id"])
            return meta["evidence_id"]

        evidence_id = _local_evidence_id(local_key, content_hash)
        captured_at = iso(now())
        tmp_content = directory / f".tmp-local-{local_key}.content"
        with open(tmp_content, "wb") as fh:
            fh.write(raw_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        if hashlib.sha256(tmp_content.read_bytes()).hexdigest() != content_hash:
            raise EvidenceIntegrityError("写盘后哈希核对失败")
        content_path = directory / f"{content_hash}.{ext}"
        if not content_path.exists():
            os.replace(tmp_content, content_path)
        else:
            if hashlib.sha256(content_path.read_bytes()).hexdigest() != content_hash:
                raise EvidenceIntegrityError("hash_mismatch: 共享内容冲突")
            tmp_content.unlink()
        meta = dict(base_meta, evidence_id=evidence_id,
                    content_file=content_path.name, captured_at=captured_at)
        tmp_meta = directory / f".tmp-local-{local_key}.meta"
        with open(tmp_meta, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        if meta_path.exists():
            raise EvidenceIntegrityError("local_meta_inconsistent: 拒绝覆盖 meta")
        os.replace(tmp_meta, meta_path)
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        self._insert_local_evidence(conn, meta, content_path)
        self._attach_local_parent(conn, meta, evidence_id, bind_md=True)
        audit(conn, action="save_local_evidence", result="created",
              evidence_id=evidence_id)
        return evidence_id

    def resume_visual_local(self, conn: sqlite3.Connection, *,
                            asset: sqlite3.Row) -> str:
        """完全重复只复用 canonical；缺失时仅扫描原有效 local meta 恢复。

        不接收本次存储周期或 parser 展示参数，避免重复导入制造新父锚外证据。
        找到多个同样自称有效的 meta 属于完整性冲突，不能任意择一恢复。
        """
        from bookkeeper.services.vision import BusinessReject

        canonical = asset["canonical_evidence_id"]
        if canonical is not None:
            # read 同时核验 evidence 登记、文件存在和原图 SHA。
            self.read(conn, canonical)
            row = conn.execute(
                "SELECT * FROM evidence WHERE evidence_id=?", (canonical,),
            ).fetchone()
            expected = (asset["source_id"], "screenshot", asset["content_hash"])
            actual = (row["source_id"], row["source_type"], row["content_hash"])
            if actual != expected:
                raise BusinessReject("canonical_evidence_inconsistent")
            return canonical

        matches: list[tuple[Path, dict]] = []
        if self.root.exists():
            for meta_path in sorted(self.root.rglob("*.meta.json")):
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError):
                    continue
                if (meta.get("storage_kind") != "local"
                        or meta.get("local_key") != asset["asset_id"]
                        or meta.get("source_type") != "screenshot"):
                    continue
                content_path = self._local_content_path(meta_path.parent, meta)
                self._recover_local_orphan(conn, meta_path, meta)
                matches.append((meta_path, meta))
        if len(matches) != 1:
            raise BusinessReject("canonical_local_meta_unavailable_or_ambiguous")
        return matches[0][1]["evidence_id"]

    def _recover_local_orphan(self, conn: sqlite3.Connection,
                              meta_path: Path, meta: dict) -> str:
        required = {
            "schema_version", "storage_kind", "evidence_id", "source_id",
            "platform", "account_id", "source_type", "profile", "local_key",
            "import_batch_key", "content_hash", "content_file", "captured_at",
            "parser_version",
        }
        if (meta.get("schema_version") != "1.0"
                or meta.get("storage_kind") != "local"
                or not required <= set(meta)):
            raise EvidenceIntegrityError("local_meta_inconsistent: meta 结构不完整")
        content_path = self._local_content_path(meta_path.parent, meta)
        if not content_path.exists():
            raise EvidenceIntegrityError("content_missing")
        if hashlib.sha256(content_path.read_bytes()).hexdigest() != meta["content_hash"]:
            raise EvidenceIntegrityError("hash_mismatch")
        self._local_parent(conn, meta)
        self._insert_local_evidence(conn, meta, content_path)
        self._attach_local_parent(
            conn, meta, meta["evidence_id"], bind_md=True)
        return meta["evidence_id"]

    def find_saved(self, conn: sqlite3.Connection, *,
                   capture_id: str, source_id: str,
                   range_start: str) -> str | None:
        """恢复入口：该采集是否已有安全保存的证据。

        只依据已持久化的 meta 文件与数据库索引；一致则复用，
        不一致或文件缺失 → L4。存在时返回 evidence_id，否则 None。
        """
        directory = self._dir_for(source_id, range_start[:7])
        meta_path = directory / f"{capture_id}.meta.json"
        if not meta_path.exists():
            return None
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        content_path = directory / meta["content_file"]
        if not content_path.exists():
            raise EvidenceIntegrityError(
                f"meta 存在但内容文件缺失: {meta_path.name}")
        if hashlib.sha256(
                content_path.read_bytes()).hexdigest() != meta["content_hash"]:
            raise EvidenceIntegrityError(
                f"已保存证据哈希不符: {meta_path.name}")
        row = conn.execute(
            "SELECT evidence_id FROM evidence WHERE evidence_id=?",
            (meta["evidence_id"],)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO evidence (evidence_id, source_id, source_type,"
                " content_hash, file_ref, captured_at, parser_version,"
                " supplement_reason) VALUES (?,?,?,?,?,?,?,?)",
                (meta["evidence_id"], meta["source_id"], "adapter_capture",
                 meta["content_hash"],
                 str(content_path.relative_to(self.root)),
                 meta["captured_at"], meta["parser_version"],
                 meta.get("supplement_reason")),
            )
        return meta["evidence_id"]

    def read(self, conn: sqlite3.Connection, evidence_id: str) -> bytes:
        """读取证据（解析重放一律走本地证据）；哈希不符或文件缺失 → L4。"""
        ev = conn.execute(
            "SELECT * FROM evidence WHERE evidence_id=?", (evidence_id,)
        ).fetchone()
        if ev is None:
            raise EvidenceIntegrityError(f"证据未登记: {evidence_id}")
        path = self.root / ev["file_ref"]
        if not path.exists():
            raise EvidenceIntegrityError(
                f"证据文件缺失: {evidence_id} -> {ev['file_ref']}")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != ev["content_hash"]:
            raise EvidenceIntegrityError(f"证据哈希不符: {evidence_id}")
        return data

    # ---------------- 孤儿恢复 ----------------

    def recover_orphans(self, conn: sqlite3.Connection) -> dict:
        """扫描证据目录，处理三种孤儿形态。不编造任何元数据。"""
        report = {"recovered": [], "l4": [], "skipped_shared": []}
        if not self.root.exists():
            return report
        parsed_local: list[tuple[Path, dict]] = []
        parsed_capture: list[tuple[Path, dict]] = []
        for meta_path in sorted(self.root.rglob("*.meta.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    raise TypeError("meta 必须是对象")
            except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
                if not meta_path.name.startswith("local-"):
                    raise  # 既有 capture meta 的异常契约保持不变。
                report["l4"].append(
                    {"meta": str(meta_path), "reason": "local_meta_inconsistent"})
                record_exception(
                    conn, level="L4", error_code="local_meta_inconsistent",
                    scope="local:unknown", blocking=True, retryable=True,
                    final_action="修复 local meta 后显式恢复")
                continue
            if meta.get("storage_kind") == "local":
                parsed_local.append((meta_path, meta))
            else:
                parsed_capture.append((meta_path, meta))

        for meta_path, meta in parsed_local:
            savepoint = "recover_local_one"
            conn.execute(f"SAVEPOINT {savepoint}")
            try:
                registered_local = conn.execute(
                    "SELECT evidence_id FROM evidence WHERE evidence_id=?",
                    (meta.get("evidence_id"),),
                ).fetchone()
                needs_recovery = registered_local is None
                if meta.get("source_type") == "screenshot":
                    parent = conn.execute(
                        "SELECT canonical_evidence_id FROM visual_asset"
                        " WHERE asset_id=?", (meta.get("local_key"),),
                    ).fetchone()
                    needs_recovery = needs_recovery or (
                        parent is not None
                        and parent["canonical_evidence_id"] is None)
                local_id = self._recover_local_orphan(conn, meta_path, meta)
                if needs_recovery:
                    audit(conn, action="recover_orphan",
                          result="recovered_from=local_parent",
                          evidence_id=local_id)
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                if needs_recovery:
                    report["recovered"].append(local_id)
            except (EvidenceIntegrityError, KeyError, TypeError, ValueError,
                    OSError, UnicodeError, sqlite3.Error) as exc:
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                code = str(exc).split(":", 1)[0]
                if code.startswith(("local_parent", "canonical_evidence")):
                    code = "local_parent_inconsistent"
                if code not in {"content_missing", "hash_mismatch",
                                "local_parent_inconsistent"}:
                    code = "local_meta_inconsistent"
                report["l4"].append(
                    {"meta": str(meta_path), "reason": code})
                record_exception(
                    conn, level="L4", error_code=code,
                    scope=f"local:{meta.get('local_key', 'unknown')}",
                    blocking=True, retryable=True,
                    final_action="验证持久化父意图后显式恢复")

        for meta_path, meta in parsed_capture:
            evidence_id = meta["evidence_id"]
            registered = conn.execute(
                "SELECT evidence_id FROM evidence WHERE evidence_id=?",
                (evidence_id,),
            ).fetchone()
            if registered:
                continue
            content_path = meta_path.parent / meta["content_file"]
            if not content_path.exists():
                report["l4"].append(
                    {"meta": str(meta_path), "reason": "content_missing"})
                continue
            actual = hashlib.sha256(content_path.read_bytes()).hexdigest()
            if actual != meta["content_hash"]:
                report["l4"].append(
                    {"meta": str(meta_path), "reason": "hash_mismatch"})
                continue
            capture = conn.execute(
                "SELECT * FROM capture_record WHERE capture_id=?",
                (meta["capture_id"],),
            ).fetchone()
            if capture is None or (
                capture["source_id"] != meta["source_id"]
                or capture["account_id"] != meta["account_id"]
                or capture["batch_key"] != meta["batch_key"]
                or capture["parser_version"] != meta["parser_version"]
                # 孤儿恢复必须核对请求区间（M2-008）
                or capture["requested_range_start"]
                != meta["requested_range_start"]
                or capture["requested_range_end"]
                != meta["requested_range_end"]
            ):
                report["l4"].append(
                    {"meta": str(meta_path),
                     "reason": "meta_capture_inconsistent"})
                continue
            # 只用已持久化 meta 信息补登记
            conn.execute(
                "INSERT INTO evidence (evidence_id, source_id, source_type,"
                " content_hash, file_ref, captured_at, parser_version,"
                " supplement_reason) VALUES (?,?,?,?,?,?,?,?)",
                (evidence_id, meta["source_id"], "adapter_capture",
                 meta["content_hash"],
                 str(content_path.relative_to(self.root)),
                 meta["captured_at"], meta["parser_version"],
                 meta.get("supplement_reason")),
            )
            audit(conn, action="recover_orphan",
                    result="recovered_from=orphan",
                    evidence_id=evidence_id)
            report["recovered"].append(evidence_id)
        # 无 meta 引用的内容文件：来源不可验证 → L4，不推进任何游标
        # 引用关系按相对完整路径判断，跨目录同名不误判（M2-008）
        referenced = set()
        for p, meta in parsed_local + parsed_capture:
            content_file = meta.get("content_file")
            if not isinstance(content_file, str):
                continue
            referenced.add(
                str((p.parent / content_file).relative_to(self.root)))
        content_pattern = re.compile(
            r"^[0-9a-f]{64}\.(json|txt|png|jpg|csv|md)$")
        for content in sorted(self.root.rglob("*")):
            rel = str(content.relative_to(self.root))
            if (content.is_file()
                    and content_pattern.match(content.name)
                    and rel not in referenced):
                report["l4"].append(
                    {"file": rel, "reason": "content_without_meta"})
        return report
