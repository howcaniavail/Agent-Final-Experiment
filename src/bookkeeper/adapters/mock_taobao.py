"""模拟淘宝订单采集适配器（OrderCaptureAdapter）。

由 YAML 场景夹具驱动，按区间返回订单记录或注入故障：
fault.at 支持 before_call / after_answer_before_evidence_save /
anchor_not_found / auth_expired。
原始响应为 JSON 字节（records 列表），模拟真实页面导出的不可信输入。
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from bookkeeper.adapters.base import (
    AdapterError,
    CaptureRequest,
    RawCapture,
)


def load_scenario(path) -> dict:
    """YAML 场景夹具加载入口（M2-007）。"""
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


class MockTaobaoAdapter:
    def __init__(self, scenario) -> None:
        if isinstance(scenario, (str, Path)):
            scenario = load_scenario(scenario)
        self.scenario = scenario
        self.calls: list[CaptureRequest] = []

    def _scenario_for(self, range_start: str) -> dict:
        for entry in self.scenario.get("orders", []):
            if entry["range"][0] == range_start:
                return entry
        return {}

    def capture(self, request: CaptureRequest) -> RawCapture:
        self.calls.append(request)
        entry = self._scenario_for(request.range_start)
        fault = entry.get("fault")
        if fault:
            at = fault.get("at")
            if at == "before_call":
                raise AdapterError(
                    "network timeout", retryable=True,
                    failure_scope="source_range",
                )
            if at == "auth_expired":
                raise AdapterError(
                    "login expired", retryable=False,
                    failure_scope="source_range",
                )
            if at == "anchor_not_found":
                raise AdapterError(
                    "anchor not found", retryable=False,
                    failure_scope="source_range",
                    evidence_available=True,
                )
        resp = entry.get("response", {})
        records = resp.get("records", [])
        raw = json.dumps(
            {
                "range": [request.range_start, request.range_end],
                "declared_count": resp.get("declared_count", len(records)),
                "empty_declared": resp.get("empty_declared", False),
                "records": records,
                "warnings": resp.get("warnings", []),
            },
            ensure_ascii=False,
        ).encode()
        capture = RawCapture(
            capture_id=request.local_uuid,
            observed_range_start=request.range_start,
            observed_range_end=request.range_end,
            captured_at=resp.get("captured_at", request.range_end),
            raw_bytes=raw,
            source_record_count=resp.get("declared_count", len(records)),
            warnings=resp.get("warnings", []),
            tool_trace=["mock_taobao.capture"],
            local_uuid=request.local_uuid,
        )
        if fault and fault.get("at") == "after_answer_before_evidence_save":
            # 已取回响应，但在调用方落盘前“进程崩溃”
            raise AdapterError(
                "process crash after answer",
                retryable=False, failure_scope="batch",
                submission_certainty="dispatched",
                evidence_available=True,
            ) from None
        return capture
