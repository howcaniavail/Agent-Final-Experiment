"""适配器协议（M2）。

两个协议，不压成同一个 collect（2026-12-28 用户修订意见）：
- OrderCaptureAdapter：淘宝式订单采集，单次 capture；
- PaymentQueryAdapter：灵光式两阶段查询（submit / get_answer /
  recover_by_local_uuid），查询状态机持久化在 services/query.py，
  不藏在适配器内部。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class CaptureRequest:
    source_id: str
    account_id: str
    batch_key: str
    range_start: str          # ISO，左闭
    range_end: str            # ISO，右开
    local_uuid: str
    request_hash: str
    overlap_policy: dict = field(default_factory=dict)  # {days: int}


# 支付查询意图与采集请求同形（提交前必须已持久化）
QueryIntent = CaptureRequest


@dataclass
class RawCapture:
    capture_id: str
    observed_range_start: str
    observed_range_end: str
    captured_at: str
    raw_bytes: bytes
    source_record_count: int | None = None   # 声明笔数（截断判断）
    source_total_minor: int | None = None    # 来源合计（统一收支口径）
    warnings: list[str] = field(default_factory=list)
    tool_trace: list[str] = field(default_factory=list)
    query_id: str | None = None              # 支付查询适用
    local_uuid: str | None = None


@dataclass(frozen=True)
class SubmissionReceipt:
    query_id: str


@dataclass(frozen=True)
class QueryReference:
    local_uuid: str
    query_id: str


class AdapterError(Exception):
    """结构化适配器异常。"""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        failure_scope: str,            # event / source_range / batch
        submission_certainty: str = "not_sent",  # not_sent / dispatched / unknown
        evidence_available: bool = False,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.failure_scope = failure_scope
        self.submission_certainty = submission_certainty
        self.evidence_available = evidence_available


class OrderCaptureAdapter(Protocol):
    def capture(self, request: CaptureRequest) -> RawCapture: ...


class PaymentQueryAdapter(Protocol):
    def submit(self, intent: QueryIntent) -> SubmissionReceipt: ...

    def get_answer(self, reference: QueryReference) -> RawCapture: ...

    def recover_by_local_uuid(self, local_uuid: str) -> QueryReference | None:
        """上游通过本地 UUID 恢复原查询。返回 None 表示无法恢复——
        这是可不具备的上游能力，不得据此重新 ask。"""
        ...
