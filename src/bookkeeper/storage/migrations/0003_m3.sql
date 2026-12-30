-- 0003_m3.sql —— M3：解析运行、观察身份重建、分类先例、账户级覆盖合同
-- 与 spec/field_dictionary.yaml v1.2.0 一致（符合性校验强制）。
-- 本迁移含 Python 数据迁移钩子（storage/migrate.py PY_MIGRATIONS[3]）：
-- observation 表安全重建，删除旧 UNIQUE(platform, account,
-- platform_record_id)，只保留 identity_key 唯一性（M3 实施设计 §4.2）。
-- 除 observation 重建外均为新表＋新索引，不 DROP 其他既有表。
-- 全部 DDL 可重入（IF NOT EXISTS），崩溃后重跑安全。

-- M3-A：解析运行（同一证据同一解析器版本一次；终态不可覆盖）
CREATE TABLE IF NOT EXISTS parse_run (
    parse_run_id   TEXT PRIMARY KEY,
    evidence_id    TEXT NOT NULL REFERENCES evidence(evidence_id),
    capture_id     TEXT REFERENCES capture_record(capture_id),
    parser_version TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN
                     ('running','succeeded','failed_deterministic')),
    result_payload TEXT,          -- JSON：完整观察候选快照与摘要；终态不覆盖
    error          TEXT,
    created_at     TEXT NOT NULL,
    finished_at    TEXT,
    UNIQUE (evidence_id, parser_version)
);

-- M3-C：动态分类先例（长期规则属版本化注册表，不在此表；无 long_term）
CREATE TABLE IF NOT EXISTS classification_precedent (
    precedent_id   TEXT PRIMARY KEY,
    profile        TEXT NOT NULL CHECK (profile IN ('course','personal')),
    scope          TEXT NOT NULL CHECK (scope IN ('single_event','scenario')),
    event_id       TEXT REFERENCES economic_event(event_id),
    context_json   TEXT,          -- scenario 必填：结构化条件
    context_fingerprint TEXT,     -- scenario 必填：规范化索引，非业务语义
    target_category_id TEXT NOT NULL,
    source_issue_id   TEXT NOT NULL REFERENCES issue(issue_id),
    source_answer_version INTEGER NOT NULL,
    confirmed_at   TEXT NOT NULL,
    effective_start TEXT NOT NULL,
    effective_end  TEXT,
    version        INTEGER NOT NULL DEFAULT 1,
    status         TEXT NOT NULL CHECK (status IN ('active','retired')),
    hit_count      INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    CHECK ((scope='single_event' AND event_id IS NOT NULL
            AND context_json IS NULL AND context_fingerprint IS NULL)
        OR (scope='scenario' AND event_id IS NULL
            AND context_json IS NOT NULL AND context_fingerprint IS NOT NULL))
);
-- 同一 profile＋事项最多一条有效单笔先例
CREATE UNIQUE INDEX IF NOT EXISTS idx_precedent_single_active
    ON classification_precedent(profile, event_id)
    WHERE scope='single_event' AND status='active';
CREATE INDEX IF NOT EXISTS idx_precedent_lookup
    ON classification_precedent(profile, status, scope, context_fingerprint);

-- M3-D：账户级来源覆盖合同（旧 source_coverage 原样保留，不读不写不
-- DROP，字典标记 superseded；本表 declaration_id 串联同一次声明组合）
CREATE TABLE IF NOT EXISTS source_coverage_contract (
    declaration_id TEXT NOT NULL,
    source_id      TEXT NOT NULL,
    account_id     TEXT NOT NULL,
    profile        TEXT NOT NULL CHECK (profile IN ('course','personal')),
    version        INTEGER NOT NULL,
    coverage_start TEXT NOT NULL,
    coverage_end   TEXT,
    source_type    TEXT NOT NULL,
    account_owner  TEXT NOT NULL,
    payment_methods_covered TEXT NOT NULL,  -- JSON list
    coverage_status TEXT NOT NULL CHECK (coverage_status IN
                     ('declared_complete','partial','unknown')),
    known_limitations TEXT,                 -- JSON list
    confirmed_at   TEXT NOT NULL,
    superseded_at  TEXT,
    PRIMARY KEY (source_id, account_id, profile, version)
);
-- 每个账户每个 profile 最多一条有效合同
CREATE UNIQUE INDEX IF NOT EXISTS idx_coverage_active
    ON source_coverage_contract(source_id, account_id, profile)
    WHERE superseded_at IS NULL;
