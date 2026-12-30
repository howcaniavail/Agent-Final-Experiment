"""注入载荷与解析结果的 Pydantic Schema。

ObservationPayload：合成观察注入载荷（tests/CLI 专用夹具工厂，M3 起
非正式业务入口）。ParsedObservation / ParseResult：M3 结构化器统一
解析输出；缺失字段必须显式 unknown，不允许省略后补造。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, field_validator


class ObservationPayload(BaseModel):
    """合成观察注入载荷。缺失字段必须显式 unknown，不允许省略后补造。"""

    record_type: Literal["order", "payment", "refund"]
    platform: str
    account: str
    platform_record_id: str
    raw_fields: dict[str, Any] = Field(default_factory=dict)
    normalized_fields: dict[str, Any] = Field(default_factory=dict)
    field_confidence: dict[str, float] = Field(default_factory=dict)
    evidence_ref: str
    parse_warnings: list[str] = Field(default_factory=list)


class ParsedObservation(BaseModel):
    """结构化器统一观察候选（M3）。platform_record_id 缺失为 None（显式
    未知），不得补造。"""

    record_type: Literal["order", "payment", "refund"]
    platform: str
    account: str
    platform_record_id: str | None
    raw_location: str
    raw_fields: dict[str, Any] = Field(default_factory=dict)
    normalized_fields: dict[str, Any] = Field(default_factory=dict)
    field_confidence: dict[str, float] = Field(default_factory=dict)
    parse_warnings: list[str] = Field(default_factory=list)


class ParseResult(BaseModel):
    """结构化器统一解析输出（M3）。信封字段用于完整性判断；
    空结果（observations=[] 且 empty_declared=true）与解析失败严格区分。"""

    parser_version: str
    source_type: str
    declared_range: list[str] | None = None
    declared_count: int | None = None
    source_total_minor: int | None = None
    empty_declared: bool = False
    adapter_warnings: list[str] = Field(default_factory=list)
    observations: list[ParsedObservation] = Field(default_factory=list)


# ---------------- M6A 图片身份与视觉候选 ----------------

class StrictModel(BaseModel):
    """M6 本地不可信输入边界：未知字段一律拒绝。"""

    model_config = ConfigDict(extra="forbid", strict=True)


class ImageIdentity(StrictModel):
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    dhash: int | None = Field(default=None, ge=0, lt=2**64)
    algorithm_version: str
    decode_status: Literal["pending", "ready", "failed"]
    error: str | None = None
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)


class VisualPreprocess(StrictModel):
    grayscale: bool = False
    contrast: float = Field(default=1.0, gt=0, le=10)
    brightness: float = Field(default=1.0, gt=0, le=10)


class VisualTransform(StrictModel):
    crop_box: list[int] | None = Field(default=None, min_length=4, max_length=4)
    rotation: Literal[0, 90, 180, 270] = 0
    preprocess: VisualPreprocess = Field(default_factory=VisualPreprocess)


class VisualEffectiveRegion(StrictModel):
    crop_box: list[int] | None = Field(default=None, min_length=4, max_length=4)
    width: int = Field(gt=0)
    height: int = Field(gt=0)


_VISUAL_FIELD_NAMES = frozenset({
    "merchant", "product", "paid_at", "paid_amount_minor",
    "platform_record_id", "consumption_kind",
})


class VisualCandidateFields(StrictModel):
    merchant: str
    product: str
    paid_at: str | None
    paid_amount_minor: int | None = Field(ge=0)
    platform_record_id: str | None
    consumption_kind: str

    @field_validator("paid_at")
    @classmethod
    def valid_paid_at(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("paid_at 必须是可解析 ISO 时间") from exc
        return value


class VisualCandidate(StrictModel):
    """固定截图提取器的候选快照；绝不直接形成观察或事项。"""

    extractor_version: str = Field(min_length=1)
    recognition_scope: str = Field(min_length=1)
    fields: VisualCandidateFields
    field_confidence: dict[str, float] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    locations: dict[str, str] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    processed_input_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    effective_region: VisualEffectiveRegion
    transform: VisualTransform

    @field_validator("field_confidence")
    @classmethod
    def valid_confidence(cls, value: dict[str, float]) -> dict[str, float]:
        if set(value) - _VISUAL_FIELD_NAMES or any(
                isinstance(score, bool) or not 0 <= score <= 1
                for score in value.values()):
            raise ValueError("候选字段置信度必须使用白名单字段且位于 0..1")
        return value

    @field_validator("locations")
    @classmethod
    def valid_locations(cls, value: dict[str, str]) -> dict[str, str]:
        if set(value) - _VISUAL_FIELD_NAMES:
            raise ValueError("候选定位包含非白名单字段")
        return value

    @field_validator("missing_fields")
    @classmethod
    def valid_missing(cls, value: list[str]) -> list[str]:
        if set(value) - _VISUAL_FIELD_NAMES or len(value) != len(set(value)):
            raise ValueError("缺失字段必须使用不重复的白名单字段")
        return value


class PackItem(BaseModel):
    """互动包包项（M4-A）。通知区包项带 notification_only=true。"""

    model_config = {"extra": "allow"}

    issue_id: str
    issue_type: str
    scope: str
    origin_period: str
    version: int
    status: str
    notification_only: bool = False


class InteractionPack(BaseModel):
    """四分区互动包（M4-A，纯派生）。同一问题只进一个分区。"""

    batch_key: str
    target_period: str
    as_of_at: str | None
    pack_hash: str
    sections: dict[str, list[PackItem]]


# ---------------- agent 工具层输入输出 Schema（M4-D） ----------------

class AgentInput(BaseModel):
    """工具输入统一边界：拒绝未知字段，profile 只由 Registry 注入。"""

    model_config = ConfigDict(extra="forbid")


class AgentBatchRunInput(AgentInput):
    """batch_run_or_resume 工具输入。"""

    batch_key: str
    trigger_type: str = "weekly"
    target_period: str | None = None


class AgentBatchKeyInput(AgentInput):
    """以 batch_key 为唯一参数的工具输入。"""

    batch_key: str


class AgentFeedbackAnswerInput(AgentInput):
    """反馈包内单条回答（未填字段表示未触及该问题）。"""

    issue_id: str
    category: str | None = None
    consumption_kind: str | None = None
    amount_minor: int | None = None
    precedent_scope: str | None = None


class AgentFeedbackInput(AgentInput):
    """feedback_submit 工具输入。"""

    batch_key: str
    feedback_batch_id: str
    answers: list[AgentFeedbackAnswerInput] = Field(default_factory=list)


class AgentEventInput(AgentInput):
    """event_show 工具输入。"""

    event_id: str


class AgentIssuesInput(AgentInput):
    """issues_list 工具输入；空值表示不过滤。"""

    status: Literal[
        "open", "pending", "answered", "resolved", "deferred", "cancelled",
    ] | None = None


class AgentEmptyInput(AgentInput):
    """无参工具输入（覆盖状态等只读查询）。"""


class AgentOutput(BaseModel):
    """工具输出允许服务新增兼容字段，核心合同由下列模型显式校验。"""

    model_config = ConfigDict(extra="allow")


class AgentBatchRunOutput(AgentOutput):
    """run_batch 摘要的跨阶段公共字段及常见阶段明细。"""

    batch_key: str
    replay: bool
    resumed_from: str | None
    result: str
    events_created: list[str] | None = None
    classify: dict[str, Any] | None = None
    issues_delivered: dict[str, Any] | None = None
    post: dict[str, Any] | None = None
    fallback: dict[str, Any] | None = None
    open_issues: int | None = None
    undisposed_events: int | None = None


class AgentPackDeliverOutput(AgentOutput):
    pack_hash: str
    delivered: list[str]
    notifications: list[str]
    final_disposition: list[str]
    skipped: int
    fallback_due: list[str]


class AgentFeedbackAnsweredOutput(AgentOutput):
    issue_id: str
    result: str


class AgentFeedbackOutput(AgentOutput):
    replayed: bool
    batch_key: str
    feedback_batch_id: str
    answered: list[AgentFeedbackAnsweredOutput] | None = None
    no_progress: list[str] | None = None
    fallbacks: dict[str, Any] | None = None
    resume: AgentBatchRunOutput | None = None


class AgentCheckpointSummary(AgentOutput):
    """批次检查点摘要；旧批次缺失的时间基准保持显式 null。"""

    target_period: str | None = None
    as_of_at: str | None = None
    created_event_ids: list[str] = Field(default_factory=list)
    fallback_due_issue_ids: list[str] = Field(default_factory=list)
    resume_stage: str | None = None
    l4: dict[str, Any] | None = None


class AgentBatchStatusOutput(AgentOutput):
    batch_key: str
    trigger_type: str
    current_stage: str
    result: str | None
    finished_at: str | None
    checkpoint: AgentCheckpointSummary


class AgentEventOutput(AgentOutput):
    event_id: str
    event_type: str
    business_time: str
    amount_minor: int | None
    currency: str
    amount_status: str
    consumption_kind: str
    match_status: str
    duplicate_status: str
    classification_status: str
    category_id: str | None
    status: str
    origin_period: str


class AgentIssueOutput(AgentOutput):
    issue_id: str
    issue_type: str
    scope: str
    status: str
    attempt_count: int
    no_progress_count: int
    origin_period: str
    version: int


class AgentIssuesOutput(RootModel[list[AgentIssueOutput]]):
    """issues_list 的列表输出。"""


class AgentCursorOutput(AgentOutput):
    source_id: str
    account_id: str
    capture_cursor: str | None
    validated_cursor: str | None


class AgentGapOutput(AgentOutput):
    gap_id: str
    source_id: str
    account_id: str
    range_start: str
    range_end: str
    reason: str
    status: str


class AgentCoverageContractOutput(AgentOutput):
    source_id: str
    account_id: str
    profile: str
    coverage_status: str
    version: int


class AgentCoverageStatusOutput(AgentOutput):
    cursors: list[AgentCursorOutput]
    gaps: list[AgentGapOutput]
    contracts: list[AgentCoverageContractOutput]
