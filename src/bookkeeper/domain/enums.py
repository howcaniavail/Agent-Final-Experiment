"""核心枚举。取值与 spec/field_dictionary.yaml、spec/state_machines.yaml 保持一致，
一致性由 tests/test_schema_conformance.py 强制校验。"""
from __future__ import annotations

from enum import Enum


class RecordType(str, Enum):
    ORDER = "order"
    PAYMENT = "payment"
    REFUND = "refund"
    ADJUSTMENT = "adjustment"
    SCREENSHOT_CANDIDATE = "screenshot_candidate"
    IMPORT_CANDIDATE = "import_candidate"


class EventType(str, Enum):
    CONSUMPTION = "consumption"
    REFUND = "refund"
    ADJUSTMENT = "adjustment"


class ConsumptionKind(str, Enum):
    ORDINARY = "ordinary_consumption"
    REFUND = "refund"
    TRANSFER = "transfer"
    CREDIT_REPAYMENT = "credit_card_or_loan_repayment"
    TOP_UP_WITHDRAWAL = "top_up_withdrawal"
    INVESTMENT_TRANSFER = "investment_transfer"
    PAID_BY_OTHER = "paid_by_other"
    FEE = "fee"
    UNDETERMINED = "undetermined"


class AmountStatus(str, Enum):
    CONFIRMED = "confirmed"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


class ClassificationStatus(str, Enum):
    UNCLASSIFIED = "unclassified"
    CONFIRMED = "confirmed"
    PROVISIONAL = "provisional"


class DuplicateStatus(str, Enum):
    UNCHECKED = "unchecked"
    CONFIRMED_NOT_DUPLICATE = "confirmed_not_duplicate"
    SUSPECTED = "suspected_duplicate_candidate"


class MatchStatus(str, Enum):
    UNMATCHED = "unmatched"
    MATCHED_HIGH = "matched_high_confidence"
    AMBIGUOUS_BLOCKED = "ambiguous_blocked"


class ParseRunStatus(str, Enum):
    """解析运行状态（M3）。终态 succeeded/failed_deterministic 不可覆盖；
    failed_deterministic 同版本永不重试（parse_same_response 策略）。"""
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED_DETERMINISTIC = "failed_deterministic"


class PrecedentScope(str, Enum):
    """分类先例适用范围（M3-C）。长期规则属版本化注册表，无 long_term。"""
    SINGLE_EVENT = "single_event"
    SCENARIO = "scenario"


class PrecedentStatus(str, Enum):
    ACTIVE = "active"
    RETIRED = "retired"


class EventStatus(str, Enum):
    CANDIDATE = "candidate"
    EVALUATING = "evaluating"
    BLOCKED = "blocked"
    READY = "ready_to_post"
    POSTED = "posted"
    DEFERRED_UNPOSTED = "deferred_unposted"
    EXCLUDED = "excluded"


class IssueStatus(str, Enum):
    OPEN = "open"
    PENDING = "pending"
    ANSWERED = "answered"
    RESOLVED = "resolved"
    DEFERRED = "deferred"
    CANCELLED = "cancelled"


class BatchStatus(str, Enum):
    CREATED = "created"
    COLLECTING = "collecting"
    PROCESSING = "processing"
    RECONCILING = "reconciling"
    AWAITING_FEEDBACK = "awaiting_feedback"
    READY_TO_POST = "ready_to_post"
    POSTING = "posting"
    COMPLETED = "completed"
    COMPLETED_WITH_OPEN_ISSUES = "completed_with_open_issues"
    FAILED = "failed"


class QueryStatus(str, Enum):
    PREPARED = "prepared"
    SUBMITTING = "submitting"
    SUBMITTED = "submitted"
    SUBMISSION_UNKNOWN = "submission_unknown"
    ANSWERED = "answered"
    EXPIRED = "expired"
    FAILED = "failed"


class PeriodStatus(str, Enum):
    OPEN = "open"
    CLOSING = "closing"
    SEALED = "sealed"
    SEALED_WITH_EXCEPTIONS = "sealed_with_exceptions"
