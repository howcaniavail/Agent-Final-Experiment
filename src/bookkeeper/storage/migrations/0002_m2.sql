-- 0002_m2.sql —— M2：采集记录、外部查询、账户级游标、覆盖缺口
-- 与 spec/field_dictionary.yaml v1.1.0 一致（符合性校验强制）。
-- 注意：source_cursor 重建仅限合成测试库；个人/真实库须用备份＋
-- 向前修复迁移，不得 DROP 重建。

CREATE TABLE capture_record (
    capture_id      TEXT PRIMARY KEY,
    capture_key     TEXT NOT NULL UNIQUE,
    batch_key       TEXT NOT NULL REFERENCES batch(batch_key),
    source_id       TEXT NOT NULL,
    account_id      TEXT NOT NULL,
    capture_purpose TEXT NOT NULL,
    attempt_no      INTEGER NOT NULL DEFAULT 1,
    requested_range_start TEXT NOT NULL,
    requested_range_end   TEXT NOT NULL,
    actual_range_start    TEXT,
    actual_range_end      TEXT,
    capture_stage   TEXT NOT NULL DEFAULT 'task_created',
    capture_status  TEXT NOT NULL DEFAULT 'running',
    failed_at_stage TEXT,
    resume_stage    TEXT,
    failure_reason  TEXT,
    validation_status TEXT NOT NULL DEFAULT 'pending',
    evidence_id     TEXT REFERENCES evidence(evidence_id),
    declared_count  INTEGER,
    parsed_count    INTEGER,
    overlap_days    INTEGER NOT NULL DEFAULT 1,
    parser_version  TEXT NOT NULL,
    warnings        TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    validated_at    TEXT
);

CREATE TABLE external_query (
    local_uuid    TEXT PRIMARY KEY,
    capture_id    TEXT NOT NULL REFERENCES capture_record(capture_id),
    batch_key     TEXT NOT NULL REFERENCES batch(batch_key),
    source_id     TEXT NOT NULL,
    account_id    TEXT NOT NULL,
    range_start   TEXT NOT NULL,
    range_end     TEXT NOT NULL,
    request_hash  TEXT NOT NULL,
    status        TEXT NOT NULL,
    query_id      TEXT,
    get_answer_attempts INTEGER NOT NULL DEFAULT 0,
    first_submitted_at TEXT,
    last_attempt_at    TEXT,
    deadline      TEXT,
    last_error    TEXT,
    evidence_id   TEXT REFERENCES evidence(evidence_id),
    version       INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE(batch_key, source_id, account_id)
);

CREATE TABLE coverage_gap (
    gap_id      TEXT PRIMARY KEY,
    gap_key     TEXT NOT NULL UNIQUE,
    source_id   TEXT NOT NULL,
    account_id  TEXT NOT NULL,
    range_start TEXT NOT NULL,
    range_end   TEXT NOT NULL,
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL,
    supplement_history TEXT,
    created_at  TEXT NOT NULL,
    resolved_at TEXT
);

-- source_cursor 重建为账户粒度（仅限合成测试库）
DROP TABLE source_cursor;
CREATE TABLE source_cursor (
    source_id  TEXT NOT NULL,
    account_id TEXT NOT NULL,
    capture_cursor   TEXT,
    validated_cursor TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (source_id, account_id)
);

ALTER TABLE observation ADD COLUMN capture_id TEXT REFERENCES capture_record(capture_id);
