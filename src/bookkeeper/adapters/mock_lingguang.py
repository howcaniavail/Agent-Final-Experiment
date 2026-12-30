"""模拟灵光支付查询适配器（PaymentQueryAdapter）。

两阶段协议：submit → get_answer；recover_by_local_uuid 是可不具备
的上游能力。场景夹具控制提交后崩溃、dispatched_unknown、超时、
截断和本地 UUID 可恢复性。
upstream 参数为共享“提供方状态”，用于模拟进程崩溃后新实例
仍能找回原查询（或不能）。
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import yaml

from bookkeeper.adapters.base import (
    AdapterError,
    QueryIntent,
    QueryReference,
    RawCapture,
    SubmissionReceipt,
)


def load_scenario(path) -> dict:
    """YAML 场景夹具加载入口（M2-007）。"""
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


class MockLingguangAdapter:
    """upstream_path：把模拟“提供方状态”持久化到 JSON 文件，
    用于真实子进程崩溃测试（进程重启后上游状态仍在）。"""

    def __init__(self, scenario, upstream: dict | None = None,
                 upstream_path=None) -> None:
        if isinstance(scenario, (str, Path)):
            scenario = load_scenario(scenario)
        self.scenario = scenario
        self.upstream_path = Path(upstream_path) if upstream_path else None
        if upstream is not None:
            self.upstream = upstream
        elif self.upstream_path and self.upstream_path.exists():
            self.upstream = json.loads(
                self.upstream_path.read_text(encoding="utf-8"))
        else:
            self.upstream = {}
        self.ask_count = 0
        self.get_answer_count = 0

    def _save_upstream(self) -> None:
        if self.upstream_path:
            self.upstream_path.parent.mkdir(parents=True, exist_ok=True)
            self.upstream_path.write_text(
                json.dumps(self.upstream, ensure_ascii=False),
                encoding="utf-8")

    def _scenario_for(self, range_start: str) -> dict:
        for entry in self.scenario.get("queries", []):
            if entry["range"][0] == range_start:
                return entry
        return {}

    def submit(self, intent: QueryIntent) -> SubmissionReceipt:
        self.ask_count += 1
        entry = self._scenario_for(intent.range_start)
        mode = entry.get("submit", "ok")
        if mode == "crash_after_send":
            # 查询已发出，本地尚未保存 query_id 即“进程崩溃”
            query_id = f"q-{uuid.uuid4().hex[:8]}"
            self.upstream[query_id] = entry
            self.upstream[f"uuid:{intent.local_uuid}"] = query_id
            self._save_upstream()
            raise AdapterError(
                "process crash after submit",
                retryable=False, failure_scope="batch",
                submission_certainty="unknown",
            )
        if mode == "timeout":
            raise AdapterError(
                "submit timeout", retryable=True,
                failure_scope="source_range",
                submission_certainty="unknown",
            )
        query_id = f"q-{uuid.uuid4().hex[:8]}"
        self.upstream[query_id] = entry
        self.upstream[f"uuid:{intent.local_uuid}"] = query_id
        self._save_upstream()
        return SubmissionReceipt(query_id=query_id)

    def get_answer(self, reference: QueryReference) -> RawCapture:
        self.get_answer_count += 1
        entry = self.upstream.get(reference.query_id)
        if entry is None:
            raise AdapterError(
                "unknown query_id", retryable=False,
                failure_scope="source_range",
            )
        answer = entry.get("answer", {})
        status = answer.get("status", "ok")
        if status == "dispatched_unknown":
            raise AdapterError(
                "dispatched_unknown", retryable=True,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )
        if status == "timeout":
            raise AdapterError(
                "get_answer timeout", retryable=True,
                failure_scope="source_range",
                submission_certainty="dispatched",
            )
        records = answer.get("records", [])
        raw = json.dumps(
            {
                "range": entry["range"],
                "declared_count": answer.get("declared_count", len(records)),
                "source_total_minor": answer.get("source_total_minor"),
                "empty_declared": answer.get("empty_declared", False),
                "records": records,
                "warnings": answer.get("warnings", []),
            },
            ensure_ascii=False,
        ).encode()
        return RawCapture(
            capture_id=reference.local_uuid,
            observed_range_start=entry["range"][0],
            observed_range_end=entry["range"][1],
            captured_at=answer.get("captured_at", entry["range"][1]),
            raw_bytes=raw,
            source_record_count=answer.get("declared_count", len(records)),
            source_total_minor=answer.get("source_total_minor"),
            warnings=answer.get("warnings", []),
            tool_trace=["mock_lingguang.get_answer"],
            query_id=reference.query_id,
            local_uuid=reference.local_uuid,
        )

    def recover_by_local_uuid(self, local_uuid: str) -> QueryReference | None:
        query_id = self.upstream.get(f"uuid:{local_uuid}")
        if query_id is None:
            return None  # 上游无法找回：不可恢复能力，不重新 ask
        entry = self.upstream.get(query_id)
        if entry is not None and entry.get("recoverable") is False:
            return None
        return QueryReference(local_uuid=local_uuid, query_id=query_id)
