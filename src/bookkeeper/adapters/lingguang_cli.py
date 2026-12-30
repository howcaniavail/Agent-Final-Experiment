"""真实灵光 CLI 支付查询适配器（隔离实现，M7）。

两阶段协议：submit（最多一次 ask）→ get_answer（原 query_id 取答）。
上游会话与查询映射持久化在独立 sidecar JSON 文件（目录 0700、文件
0600、原子替换），不依赖上游 pending.jsonl，不新建 SQLite 表。

安全边界：
- 子进程仅以参数列表调用（shell=False），不读取或打印 Cookie/环境变量；
- 异常消息只包含稳定错误码、退出码或异常类型名，绝不拼接上游
  stdout/stderr 原文或 runner 异常文本，避免泄露 Cookie/完整账单；
- 单次 get_answer 只调用一次 CLI，由上游 --wait 等待，不在适配器内轮询。
- 上游 warnings 默认原样保留并触发完整性阻断；仅实测确认的
  turn/cot/start、turn/cot/finish 生命周期事件列入 explained_warnings，
  其他未知事件或混合警告不会被过滤。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from bookkeeper.adapters.base import (
    AdapterError,
    QueryIntent,
    QueryReference,
    RawCapture,
    SubmissionReceipt,
)
from bookkeeper.domain.enums import ConsumptionKind
from bookkeeper.domain.timeutil import iso, now

TEMPLATE_VERSION = "lingguang-payment-query-1.0"
ENVELOPE_FORMAT_VERSION = "lingguang-payment-envelope-1.0"
SIDECAR_SCHEMA_VERSION = 1
RANGE_BASIS_NOTE = "区间仍须由上游正文确认（当前仅为请求区间回显）"

DEFAULT_GET_ANSWER_WAIT_SECONDS = 45
DEFAULT_PROCESS_TIMEOUT_SECONDS = 120.0

CONTRACT_COLUMNS = (
    "tx_id",
    "merchant",
    "product",
    "paid_at",
    "paid_amount",
    "consumption_kind",
    "merchant_order_no",
)

_AUTH_PATTERNS = (
    "autherror",
    "auth_error",
    "unauthorized",
    "invalid cookie",
    "cookie invalid",
    "cookie expired",
    "login required",
    "not logged in",
    "未登录",
    "登录失效",
    "登录过期",
    "请重新登录",
    "认证失败",
)

_RATE_LIMIT_PATTERNS = (
    "ratelimiterror",
    "rate_limit",
    "rate limit",
    "too many requests",
    "限流",
    "频率限制",
    "操作过于频繁",
)


class CliRunner(Protocol):
    """子进程执行抽象；测试注入 fake，不触发真实进程或网络。"""

    def run(self, argv: list[str], *, timeout: float) -> Any:
        """返回含 returncode/stdout/stderr 属性的结果对象。"""
        ...


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class SubprocessRunner:
    """默认子进程 runner：列表参数、无 shell、不继承额外环境修改。"""

    def run(self, argv: list[str], *, timeout: float) -> CommandResult:
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            text=False,
            timeout=timeout,
            shell=False,
            check=False,
        )
        stdout = (completed.stdout or b"").decode("utf-8", errors="replace")
        stderr = (completed.stderr or b"").decode("utf-8", errors="replace")
        return CommandResult(
            returncode=int(completed.returncode),
            stdout=stdout,
            stderr=stderr,
        )


def build_query_prompt(intent: QueryIntent) -> str:
    """生成固定版本查询模板（只约束输出，不预设上游一定遵守）。"""
    kinds = " / ".join(k.value for k in ConsumptionKind)
    header = "| " + " | ".join(CONTRACT_COLUMNS) + " |"
    sep = "| " + " | ".join(["---"] * len(CONTRACT_COLUMNS)) + " |"
    return (
        "请仅查询支付宝账单在指定区间内的支出与退款记录（只读查询，"
        f"区间左闭右开，时区 Asia/Shanghai）。模板版本：{TEMPLATE_VERSION}\n"
        f"请求区间：{intent.range_start} 至 {intent.range_end}（左闭右开）\n"
        "严格要求：\n"
        "1. 只能针对上述请求区间输出，不得扩大、缩小或更改区间。\n"
        "2. 输出一行机器可识别的区间声明，格式严格为：\n"
        f"查询区间: [{intent.range_start}, {intent.range_end})\n"
        "3. 输出一个 Markdown 明细表，表头列名严格为以下七列（缺失标识"
        "单元格留空，严禁编造）：\n"
        f"{header}\n{sep}\n"
        "字段口径：paid_at 为 ISO 8601 时间（如 "
        "2026-12-01T12:34:56+08:00）；paid_amount 单位为元（CNY），"
        "支出为正数、退款为负数（如 -12.30）、0 元写 0.00，最多两位小数；"
        f"consumption_kind 只能取以下枚举值：{kinds}，不确定填 "
        "undetermined。\n"
        "4. 表格后单独两行输出明细笔数与支出合计（支出合计为明细 "
        "paid_amount 的代数和）：\n"
        "明细笔数: 0\n"
        "支出合计: 0.00\n"
        "（示例数值仅为格式说明，必须替换为本区间实际值。）\n"
        "5. 仅当该区间确实无任何支出/退款记录且明细表 0 行数据时，额外"
        "单独输出一行：\n"
        "空结果声明: 该查询区间无支出记录\n"
        "非空区间严禁输出该行。\n"
        "6. 缺失 tx_id 或 merchant_order_no 时必须留空；除上述区间行、"
        "明细表、汇总行及适用的空结果声明行外，不输出其他表格。"
    )


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _to_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    return "" if value is None else str(value)


def _looks_like_auth(text: str) -> bool:
    lowered = text.lower()
    return any(p in lowered for p in _AUTH_PATTERNS) or "401" in lowered


def _looks_like_rate_limit(text: str) -> bool:
    lowered = text.lower()
    return (any(p in lowered for p in _RATE_LIMIT_PATTERNS)
            or "429" in lowered)


_UNKNOWN_EVENT_WARNING_PREFIX = "未知事件类型: "
_EXPLAINED_COT_LIFECYCLE_EVENTS = frozenset({
    "turn/cot/start", "turn/cot/finish",
})


def _partition_upstream_warnings(warnings: list[str]) -> tuple[list[str], list[str]]:
    """仅解释已实测的 cot 生命周期事件，其余警告保持阻断。

    返回 (explained, unexplained)。同一警告混合已知与未知事件时整条保留为
    unexplained，避免拆分警告后掩盖未知部分。
    """
    explained: list[str] = []
    unexplained: list[str] = []
    for warning in warnings:
        if warning.startswith(_UNKNOWN_EVENT_WARNING_PREFIX):
            events = [item.strip() for item in
                      warning[len(_UNKNOWN_EVENT_WARNING_PREFIX):].split(",")]
            if events and all(
                    item in _EXPLAINED_COT_LIFECYCLE_EVENTS for item in events):
                explained.append(warning)
                continue
        unexplained.append(warning)
    return explained, unexplained


class LingguangCliPaymentAdapter:
    """基于独立安装 lingguang CLI 的 PaymentQueryAdapter 实现。"""

    def __init__(
        self,
        *,
        sidecar_dir: str | Path,
        cli_path: str = "lingguang",
        runner: CliRunner | Callable[..., Any] | None = None,
        process_timeout_seconds: float = DEFAULT_PROCESS_TIMEOUT_SECONDS,
        get_answer_wait_seconds: int = DEFAULT_GET_ANSWER_WAIT_SECONDS,
    ) -> None:
        self.sidecar_dir = Path(sidecar_dir)
        self.cli_path = cli_path
        self.runner = runner if runner is not None else SubprocessRunner()
        self.process_timeout_seconds = float(process_timeout_seconds)
        self.get_answer_wait_seconds = int(get_answer_wait_seconds)
        self._lock = threading.Lock()
        self._ensure_private_dir(self.sidecar_dir)

    @staticmethod
    def _ensure_private_dir(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o700)

    def _record_path(self, local_uuid: str) -> Path:
        digest = hashlib.sha256(local_uuid.encode("utf-8")).hexdigest()
        return self.sidecar_dir / f"{digest}.json"

    def _read_record(self, local_uuid: str) -> dict[str, Any] | None:
        path = self._record_path(local_uuid)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AdapterError(
                f"sidecar_corrupt:{type(exc).__name__}",
                retryable=False,
                failure_scope="batch",
                submission_certainty="unknown",
            ) from exc
        if not isinstance(data, dict) or data.get("local_uuid") != local_uuid:
            raise AdapterError(
                "sidecar_invalid_schema",
                retryable=False,
                failure_scope="batch",
                submission_certainty="unknown",
            )
        return data

    def _write_record_atomic(self, record: dict[str, Any]) -> None:
        self._ensure_private_dir(self.sidecar_dir)
        target = self._record_path(record["local_uuid"])
        payload = _canonical_json_bytes(record)
        tmp_name: str | None = None
        fd: int | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.sidecar_dir), prefix=".sidecar-", suffix=".tmp")
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as handle:
                fd = None
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target)
            tmp_name = None
            os.chmod(target, 0o600)
            self._fsync_dir(self.sidecar_dir)
        finally:
            if fd is not None:
                os.close(fd)
            if tmp_name is not None and os.path.exists(tmp_name):
                os.unlink(tmp_name)

    @staticmethod
    def _fsync_dir(path: Path) -> None:
        dir_fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        finally:
            os.close(dir_fd)

    def _invoke(self, argv: list[str]) -> tuple[int, str, str]:
        try:
            if hasattr(self.runner, "run"):
                result = self.runner.run(
                    list(argv), timeout=self.process_timeout_seconds)
            else:
                result = self.runner(
                    list(argv), timeout=self.process_timeout_seconds)
        except (subprocess.TimeoutExpired, TimeoutError) as exc:
            raise _RunnerTimeout from exc
        except Exception as exc:
            raise _RunnerTransport(type(exc).__name__) from exc
        try:
            rc = int(result.returncode)
        except (AttributeError, TypeError, ValueError) as exc:
            raise _RunnerTransport("InvalidResult") from exc
        return rc, _to_text(result.stdout), _to_text(result.stderr)

    def submit(self, intent: QueryIntent) -> SubmissionReceipt:
        with self._lock:
            existing = self._read_record(intent.local_uuid)
            if existing is not None:
                return self._reuse_existing_locked(intent, existing)
            return self._first_submit_locked(intent)

    def _reuse_existing_locked(
        self, intent: QueryIntent, record: dict[str, Any],
    ) -> SubmissionReceipt:
        stored_hash = record.get("request_hash")
        if stored_hash != intent.request_hash:
            raise AdapterError(
                "request_hash_mismatch_for_local_uuid",
                retryable=False,
                failure_scope="batch",
                submission_certainty="not_sent",
            )
        query_id = record.get("query_id")
        if isinstance(query_id, str) and query_id:
            return SubmissionReceipt(query_id=query_id)
        certainty = record.get("submission_certainty")
        if certainty not in ("not_sent", "dispatched", "unknown"):
            certainty = "unknown"
        raise AdapterError(
            f"local_uuid_already_attempted_no_reask:{record.get('status')}",
            retryable=bool(record.get("retryable", True)),
            failure_scope="source_range",
            submission_certainty=certainty,
        )

    def _first_submit_locked(self, intent: QueryIntent) -> SubmissionReceipt:
        session_id = str(uuid.uuid4())
        ts = iso(now())
        record: dict[str, Any] = {
            "schema_version": SIDECAR_SCHEMA_VERSION,
            "local_uuid": intent.local_uuid,
            "session_id": session_id,
            "query_id": None,
            "request_hash": intent.request_hash,
            "account_alias": intent.account_id,
            "source_id": intent.source_id,
            "batch_key": intent.batch_key,
            "range_start": intent.range_start,
            "range_end": intent.range_end,
            "template_version": TEMPLATE_VERSION,
            "status": "submitting",
            "submission_certainty": "unknown",
            "retryable": True,
            "created_at": ts,
            "updated_at": ts,
        }
        # 真实 ask 前先持久化（进程崩溃也留下已尝试痕迹，绝不重发）
        self._write_record_atomic(record)

        prompt = build_query_prompt(intent)
        argv = [self.cli_path, "ask", prompt,
                "--session", session_id, "--json"]
        try:
            rc, stdout, stderr = self._invoke(argv)
        except _RunnerTimeout:
            record.update(status="submit_timeout_unknown",
                          updated_at=iso(now()))
            self._write_record_atomic(record)
            raise AdapterError(
                "submit_timeout_unknown",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="unknown",
            ) from None
        except _RunnerTransport as exc:
            record.update(status="submit_transport_unknown",
                          updated_at=iso(now()))
            self._write_record_atomic(record)
            raise AdapterError(
                f"submit_transport_unknown:{exc.args[0]}",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="unknown",
            ) from None

        payload = self._parse_json_dict(stdout)
        kind = self._classify_error(rc, stdout, stderr, payload)
        if kind == "auth":
            record.update(status="auth_failed", submission_certainty="not_sent",
                          retryable=False, updated_at=iso(now()))
            self._write_record_atomic(record)
            raise AdapterError(
                "auth_expired_or_invalid",
                retryable=False,
                failure_scope="batch",
                submission_certainty="not_sent",
            )
        if kind == "rate_limit":
            record.update(status="rate_limited_unknown",
                          submission_certainty="unknown",
                          retryable=True, updated_at=iso(now()))
            self._write_record_atomic(record)
            raise AdapterError(
                "rate_limited_unknown_submission",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="unknown",
            )

        status = payload.get("status") if payload is not None else None
        if rc != 0 or payload is None:
            record.update(status="submit_failed_unknown",
                          submission_certainty="unknown",
                          retryable=True, updated_at=iso(now()))
            self._write_record_atomic(record)
            code = ("invalid_json" if payload is None else f"nonzero_exit:{rc}")
            raise AdapterError(
                f"submit_result_uncertain:{code}",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="unknown",
            )

        if status in ("submitted", "accepted"):
            query_id = payload.get("query_id")
            if not isinstance(query_id, str) or not query_id:
                record.update(status="missing_query_id_unknown",
                              updated_at=iso(now()))
                self._write_record_atomic(record)
                raise AdapterError(
                    "submitted_without_query_id_unknown",
                    retryable=True,
                    failure_scope="source_range",
                    submission_certainty="unknown",
                )
            returned_session = payload.get("session_id")
            if isinstance(returned_session, str) and returned_session:
                record["session_id"] = returned_session
            record.update(query_id=query_id, status="submitted",
                          submission_certainty="dispatched",
                          retryable=False, updated_at=iso(now()))
            self._write_record_atomic(record)
            return SubmissionReceipt(query_id=query_id)

        if status == "dispatched_unknown":
            query_id = payload.get("query_id")
            returned_session = payload.get("session_id")
            if isinstance(query_id, str) and query_id:
                record["query_id"] = query_id
            if isinstance(returned_session, str) and returned_session:
                record["session_id"] = returned_session
            record.update(status="dispatched_unknown",
                          submission_certainty="unknown",
                          retryable=True, updated_at=iso(now()))
            self._write_record_atomic(record)
            raise AdapterError(
                "dispatched_unknown",
                submission_certainty="unknown",
                retryable=True,
                failure_scope="source_range",
            )

        record.update(status="unexpected_ask_status",
                      submission_certainty="unknown",
                      retryable=False, updated_at=iso(now()))
        self._write_record_atomic(record)
        raise AdapterError(
            "unexpected_ask_business_status",
            retryable=False,
            failure_scope="source_range",
            submission_certainty="unknown",
        )

    @staticmethod
    def _parse_json_dict(stdout: str) -> dict[str, Any] | None:
        try:
            data = json.loads(stdout)
        except (json.JSONDecodeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _classify_error(
        rc: int, stdout: str, stderr: str,
        payload: dict[str, Any] | None,
    ) -> str | None:
        structured_text = ""
        if payload is not None:
            for key in ("error_type", "error_code", "error", "message", "status"):
                value = payload.get(key)
                if isinstance(value, str):
                    structured_text += " " + value
        if rc == 0 and payload is not None and payload.get("status") in (
            "submitted", "accepted", "done", "pending",
            "dispatched_unknown", "awaiting_confirmation",
        ):
            return None
        probe_text = f"{structured_text}\n{stderr}\n{stdout}"
        if _looks_like_auth(probe_text):
            return "auth"
        if _looks_like_rate_limit(probe_text):
            return "rate_limit"
        return None

    def get_answer(self, reference: QueryReference) -> RawCapture:
        with self._lock:
            record = self._read_record(reference.local_uuid)
        if record is None:
            raise AdapterError(
                "sidecar_mapping_missing_for_get_answer",
                retryable=False,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )
        session_id = record.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise AdapterError(
                "sidecar_session_missing_for_get_answer",
                retryable=False,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )
        if record.get("query_id") != reference.query_id:
            raise AdapterError(
                "query_id_mismatch_with_sidecar",
                retryable=False,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )

        argv = [
            self.cli_path, "answer", reference.query_id,
            "--session", session_id,
            "--wait", str(self.get_answer_wait_seconds),
            "--json",
        ]
        try:
            rc, stdout, stderr = self._invoke(argv)
        except _RunnerTimeout:
            raise AdapterError(
                "get_answer_timeout",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="dispatched",
            ) from None
        except _RunnerTransport as exc:
            raise AdapterError(
                f"get_answer_transport_error:{exc.args[0]}",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="dispatched",
            ) from None

        payload = self._parse_json_dict(stdout)
        kind = self._classify_error(rc, stdout, stderr, payload)
        if kind == "auth":
            raise AdapterError(
                "auth_expired_or_invalid_on_get_answer",
                retryable=False,
                failure_scope="batch",
                submission_certainty="dispatched",
            )
        if kind == "rate_limit":
            raise AdapterError(
                "rate_limited_on_get_answer",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )
        if rc != 0:
            raise AdapterError(
                f"get_answer_nonzero_exit:{rc}",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )
        if payload is None:
            raise AdapterError(
                "get_answer_invalid_json",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )

        status = payload.get("status")
        if status == "done":
            text = payload.get("text")
            if not isinstance(text, str):
                raise AdapterError(
                    "get_answer_done_invalid_text",
                    retryable=False,
                    failure_scope="source_range",
                    submission_certainty="dispatched",
                )
            raw_warnings = payload.get("warnings")
            if raw_warnings is None:
                raw_warnings = []
            if (not isinstance(raw_warnings, list)
                    or not all(isinstance(w, str) for w in raw_warnings)):
                raise AdapterError(
                    "get_answer_done_invalid_warnings",
                    retryable=False,
                    failure_scope="source_range",
                    submission_certainty="dispatched",
                )
            explained_warnings, unexplained_warnings = \
                _partition_upstream_warnings(raw_warnings)
            raw_tools = payload.get("tools")
            if not isinstance(raw_tools, list):
                raw_tools = []
            tools = [t for t in raw_tools if isinstance(t, str)]
            captured_at = iso(now())
            envelope = {
                "format_version": ENVELOPE_FORMAT_VERSION,
                "request": {
                    "source_id": record.get("source_id"),
                    "account_id": record.get("account_alias"),
                    "batch_key": record.get("batch_key"),
                    "local_uuid": reference.local_uuid,
                    "range_start": record.get("range_start"),
                    "range_end": record.get("range_end"),
                    "request_hash": record.get("request_hash"),
                    "template_version": record.get("template_version"),
                },
                "range_basis": "request_echo_only",
                "range_confirmation_note": RANGE_BASIS_NOTE,
                "session_id": session_id,
                "query_id": reference.query_id,
                "status": status,
                "text": text,
                "tools": list(raw_tools),
                "warnings": list(unexplained_warnings),
                "explained_warnings": list(explained_warnings),
                "captured_at": captured_at,
            }
            return RawCapture(
                capture_id=reference.local_uuid,
                observed_range_start=str(record.get("range_start")),
                observed_range_end=str(record.get("range_end")),
                captured_at=captured_at,
                raw_bytes=_canonical_json_bytes(envelope),
                source_record_count=None,
                source_total_minor=None,
                warnings=list(unexplained_warnings),
                tool_trace=tools + [
                    f"upstream_explained_warning:{warning}"
                    for warning in explained_warnings
                ],
                query_id=reference.query_id,
                local_uuid=reference.local_uuid,
            )
        if status == "pending":
            raise AdapterError(
                "get_answer_pending",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )
        if status == "dispatched_unknown":
            raise AdapterError(
                "get_answer_dispatched_unknown_no_reask",
                retryable=True,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )
        if status == "awaiting_confirmation":
            # 保守停止自动流程转人工，不重新 ask，不扩展共享状态机
            raise AdapterError(
                "awaiting_confirmation_manual_required",
                retryable=False,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )
        raise AdapterError(
            "get_answer_unknown_business_status",
            retryable=False,
            failure_scope="source_range",
            submission_certainty="dispatched",
        )

    def recover_by_local_uuid(self, local_uuid: str) -> QueryReference | None:
        """只查询本地 sidecar 持久化映射，绝不访问网络或重新 ask。"""
        record = self._read_record(local_uuid)
        if record is None:
            return None
        query_id = record.get("query_id")
        if not isinstance(query_id, str) or not query_id:
            return None
        return QueryReference(local_uuid=local_uuid, query_id=query_id)


class _RunnerTimeout(Exception):
    pass


class _RunnerTransport(Exception):
    pass
