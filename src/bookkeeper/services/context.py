"""运行上下文（M2）：集中承载适配器、来源配置、证据目录、锁目录。

run_batch(context=None) 时保持 M1 合成闭环；M1 注入旁路继续有效，
但不得作为 M2 采集链路验收证据。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.rules import Registry


@dataclass
class SourceConfig:
    source_id: str
    account_id: str
    source_type: str            # order / payment
    adapter: object             # OrderCaptureAdapter | PaymentQueryAdapter
    coverage_start: str         # ISO date
    overlap_days: int = 1       # 默认 1 天，按来源可配置
    parser_version: str | None = None  # None 时按 source_type 取默认解析版本
    # 支付来源：merchant_order_no 可指向的消费平台账户集合（M3-B §7.1）。
    # None=动态解析账户唯一性；恰好一个元素才允许精确关联；
    # 多元素时含 merchant_order_no 的支付一律进冲突路径，不自动关联。
    order_account_scope: list[tuple[str, str]] | None = None


@dataclass
class RunContext:
    registry: Registry
    evidence_store: EvidenceStore
    lock_dir: Path
    sources: list[SourceConfig] = field(default_factory=list)
