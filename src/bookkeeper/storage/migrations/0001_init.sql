-- M1 初始 Schema（手写迁移，路线 b）
-- 与 spec/field_dictionary.yaml 的一致性由 tests/test_schema_conformance.py 强制校验。
-- 金额一律整数分；时间一律 ISO 字符串（Asia/Shanghai）。

CREATE TABLE evidence (
    evidence_id      TEXT PRIMARY KEY,
    source_id        TEXT NOT NULL,
    source_type      TEXT NOT NULL,
    content_hash     TEXT NOT NULL,          -- SHA-256，只用于完整性，不作交易身份
    file_ref         TEXT NOT NULL,
    captured_at      TEXT NOT NULL,
    parser_version   TEXT NOT NULL,
    supplement_reason TEXT
    -- 禁止保存明文 Cookie 或认证参数（spec evidence.forbidden）
);

CREATE TABLE observation (
    observation_id   TEXT PRIMARY KEY,
    record_type      TEXT NOT NULL,
    platform         TEXT NOT NULL,
    account          TEXT NOT NULL,
    platform_record_id TEXT,
    raw_location     TEXT,
    observation_fingerprint TEXT NOT NULL,
    raw_fields       TEXT NOT NULL,          -- JSON
    normalized_fields TEXT NOT NULL,         -- JSON；缺失显式 unknown
    field_confidence TEXT NOT NULL,          -- JSON
    evidence_ref     TEXT NOT NULL REFERENCES evidence(evidence_id),
    parse_warnings   TEXT NOT NULL,          -- JSON list
    -- 来源观察身份：平台+账户+平台稳定记录ID（去重依据）
    UNIQUE (platform, account, platform_record_id)
);

CREATE TABLE economic_event (
    event_id         TEXT PRIMARY KEY,
    event_type       TEXT NOT NULL,
    business_time    TEXT NOT NULL,          -- 消费=paid_at，退款=refunded_at
    amount_minor     INTEGER,                -- amount_status=unknown 时为 NULL
    currency         TEXT NOT NULL DEFAULT 'CNY',
    amount_status    TEXT NOT NULL CHECK (amount_status IN ('confirmed','estimated','unknown')),
    recognition_basis TEXT,                  -- unknown 时为 NULL，不得伪造
    consumption_kind TEXT NOT NULL,
    match_status     TEXT NOT NULL,
    personal_consumption_confirmed INTEGER NOT NULL,
    paid_amount_confirmed          INTEGER NOT NULL,
    duplicate_status TEXT NOT NULL,
    classification_status TEXT NOT NULL,
    category_id      TEXT,
    status           TEXT NOT NULL,
    origin_period    TEXT NOT NULL
);

CREATE TABLE event_observation (
    event_id       TEXT NOT NULL REFERENCES economic_event(event_id),
    observation_id TEXT NOT NULL REFERENCES observation(observation_id),
    PRIMARY KEY (event_id, observation_id)
);

CREATE TABLE ledger_entry (
    entry_id         TEXT PRIMARY KEY,
    event_id         TEXT NOT NULL REFERENCES economic_event(event_id),
    entry_type       TEXT NOT NULL,
    amount_minor     INTEGER NOT NULL,
    currency         TEXT NOT NULL,
    accounting_period TEXT NOT NULL,
    posted_at        TEXT NOT NULL,
    amount_status    TEXT NOT NULL CHECK (amount_status IN ('confirmed','estimated')),
    rule_version     TEXT NOT NULL,
    adjustment_version INTEGER NOT NULL DEFAULT 0,
    adjustment_of    TEXT REFERENCES ledger_entry(entry_id),
    posting_key      TEXT NOT NULL UNIQUE    -- event_id+entry_type+period+adjustment_version
);

CREATE TABLE refund_allocation (
    allocation_id    TEXT PRIMARY KEY,
    refund_event_id  TEXT NOT NULL REFERENCES economic_event(event_id),
    original_event_id TEXT REFERENCES economic_event(event_id),  -- 未关联退款为 NULL
    allocated_amount_minor INTEGER NOT NULL,
    adjustment_type  TEXT NOT NULL,
    note             TEXT
);

CREATE TABLE issue (
    issue_id         TEXT PRIMARY KEY,
    issue_type       TEXT NOT NULL,
    scope            TEXT NOT NULL,
    status           TEXT NOT NULL,
    blocking_flag    INTEGER NOT NULL,
    attempt_count    INTEGER NOT NULL DEFAULT 0,
    no_progress_count INTEGER NOT NULL DEFAULT 0,
    deadline         TEXT,
    origin_period    TEXT NOT NULL,
    version          INTEGER NOT NULL DEFAULT 1,
    evidence_refs    TEXT,                   -- JSON
    resolution       TEXT,                   -- JSON
    fallback_record  TEXT                    -- JSON
);

CREATE TABLE batch (
    batch_key        TEXT PRIMARY KEY,       -- 确定性键，重放复用
    trigger_type     TEXT NOT NULL,
    current_stage    TEXT NOT NULL,
    checkpoint       TEXT NOT NULL,          -- JSON，数据库提交后才更新
    platform_status  TEXT,
    result           TEXT,
    finished_at      TEXT
);

CREATE TABLE period_ledger (
    period           TEXT PRIMARY KEY,
    status           TEXT NOT NULL,
    coverage_status  TEXT NOT NULL,
    sealed_at        TEXT,
    report_versions  TEXT NOT NULL,          -- JSON
    exception_summary TEXT
);

CREATE TABLE source_coverage (
    source_id        TEXT PRIMARY KEY,
    source_type      TEXT NOT NULL,
    account_owner    TEXT NOT NULL,
    payment_methods_covered TEXT NOT NULL,   -- JSON
    coverage_start   TEXT NOT NULL,
    coverage_status  TEXT NOT NULL,
    known_limitations TEXT,
    confirmed_at     TEXT NOT NULL
);

CREATE TABLE source_cursor (
    source_id        TEXT PRIMARY KEY,
    capture_cursor   TEXT,
    validated_cursor TEXT,
    coverage_gaps    TEXT NOT NULL           -- JSON list，游标不得越过未登记缺口
);

CREATE TABLE exception_record (
    exception_id     TEXT PRIMARY KEY,
    level            TEXT NOT NULL,          -- L1-L5
    error_code       TEXT NOT NULL,
    scope            TEXT NOT NULL,
    blocking         INTEGER NOT NULL,
    retryable        INTEGER NOT NULL,
    final_action     TEXT,
    created_at       TEXT NOT NULL
);

CREATE TABLE audit_record (
    audit_id         TEXT PRIMARY KEY,
    batch_id         TEXT,
    event_id         TEXT,
    issue_id         TEXT,
    evidence_id      TEXT,
    actor            TEXT NOT NULL,
    action           TEXT NOT NULL,
    rule_version     TEXT,
    decision         TEXT,                   -- JSON
    result           TEXT NOT NULL,
    timestamp        TEXT NOT NULL
);
