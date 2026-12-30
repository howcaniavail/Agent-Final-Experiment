-- 0005_m6.sql —— M6 七张纯追加表；M6A 只实现视觉三表业务。
-- 不修改 0001—0004；全部 CREATE 可重入。MD/规则/基线表仅建结构。

CREATE TABLE IF NOT EXISTS visual_asset (
    asset_id             TEXT PRIMARY KEY,
    profile              TEXT NOT NULL CHECK (profile IN ('course','personal')),
    source_id            TEXT NOT NULL,
    platform             TEXT NOT NULL,
    account_id           TEXT NOT NULL,
    canonical_evidence_id TEXT REFERENCES evidence(evidence_id),
    content_hash         TEXT NOT NULL,
    dhash                TEXT,
    algorithm_version    TEXT NOT NULL,
    decode_status        TEXT NOT NULL CHECK (decode_status IN ('pending','ready','failed')),
    error                TEXT,
    created_at           TEXT NOT NULL,
    UNIQUE(profile, source_id, account_id, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_visual_asset_pair_scope
    ON visual_asset(profile, dhash);

CREATE TABLE IF NOT EXISTS visual_attempt (
    attempt_id            TEXT PRIMARY KEY,
    asset_id              TEXT NOT NULL REFERENCES visual_asset(asset_id),
    attempt_no            INTEGER NOT NULL CHECK (attempt_no BETWEEN 1 AND 2),
    execution_token       TEXT,
    lease_until           TEXT,
    input_fingerprint     TEXT NOT NULL,
    input_manifest        TEXT NOT NULL,
    extractor_version     TEXT NOT NULL,
    recognition_scope     TEXT NOT NULL,
    status                TEXT NOT NULL CHECK (status IN ('running','succeeded','failed')),
    result_payload        TEXT,
    result_hash           TEXT,
    review_status         TEXT NOT NULL CHECK (review_status IN
        ('pending_review','needs_supplement','accepted','rejected','promoted','conflict')),
    committed_intent_hash TEXT,
    commit_refs           TEXT,
    committed_at          TEXT,
    error                 TEXT,
    created_at            TEXT NOT NULL,
    finished_at           TEXT,
    UNIQUE(asset_id, attempt_no),
    UNIQUE(asset_id, input_fingerprint)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_visual_attempt_one_accepted
    ON visual_attempt(asset_id)
    WHERE review_status IN ('accepted','promoted');
CREATE INDEX IF NOT EXISTS idx_visual_attempt_supplement
    ON visual_attempt(review_status, asset_id);

CREATE TABLE IF NOT EXISTS visual_pair (
    pair_id           TEXT PRIMARY KEY,
    profile           TEXT NOT NULL CHECK (profile IN ('course','personal')),
    left_asset_id     TEXT NOT NULL REFERENCES visual_asset(asset_id),
    right_asset_id    TEXT NOT NULL REFERENCES visual_asset(asset_id),
    algorithm_version TEXT NOT NULL,
    distance          INTEGER NOT NULL CHECK (distance BETWEEN 0 AND 64),
    threshold_version TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN
        ('candidate','confirmed_distinct','confirmed_related')),
    decision_version  INTEGER NOT NULL DEFAULT 0,
    decision_reason   TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE(profile, left_asset_id, right_asset_id, algorithm_version, threshold_version),
    CHECK(left_asset_id < right_asset_id)
);
CREATE INDEX IF NOT EXISTS idx_visual_pair_right
    ON visual_pair(right_asset_id);

CREATE TABLE IF NOT EXISTS import_document (
    document_id         TEXT PRIMARY KEY,
    source_id           TEXT NOT NULL,
    platform            TEXT NOT NULL,
    account_id          TEXT NOT NULL,
    profile             TEXT NOT NULL CHECK (profile IN ('course','personal')),
    evidence_id         TEXT NOT NULL REFERENCES evidence(evidence_id),
    content_hash        TEXT NOT NULL,
    source_name         TEXT NOT NULL,
    document_type       TEXT NOT NULL,
    status              TEXT NOT NULL,
    active_parse_run_id TEXT REFERENCES parse_run(parse_run_id),
    init_batch_key      TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE(source_id, account_id, profile, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_import_document_active_run
    ON import_document(active_parse_run_id);

CREATE TABLE IF NOT EXISTS import_record (
    record_id                 TEXT PRIMARY KEY,
    document_id               TEXT NOT NULL REFERENCES import_document(document_id),
    parse_run_id              TEXT NOT NULL REFERENCES parse_run(parse_run_id),
    record_key                TEXT NOT NULL,
    record_kind               TEXT NOT NULL,
    heading_path              TEXT NOT NULL,
    line_start                INTEGER NOT NULL,
    line_end                  INTEGER NOT NULL,
    raw_text                  TEXT NOT NULL,
    payload_json              TEXT NOT NULL,
    payload_hash              TEXT NOT NULL,
    parse_status              TEXT NOT NULL,
    error_code                TEXT,
    review_status             TEXT NOT NULL,
    commit_status             TEXT NOT NULL CHECK (commit_status IN
        ('uncommitted','committed','reused','conflict','identity_mapping_required')),
    committed_intent_hash     TEXT,
    committed_observation_id  TEXT REFERENCES observation(observation_id),
    committed_event_id        TEXT REFERENCES economic_event(event_id),
    committed_at              TEXT,
    commit_refs               TEXT,
    reconciliation_status     TEXT,
    reconciliation_json       TEXT,
    created_at                TEXT NOT NULL,
    updated_at                TEXT NOT NULL,
    UNIQUE(parse_run_id, record_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_import_record_one_committed
    ON import_record(document_id, record_key)
    WHERE commit_status='committed';
CREATE INDEX IF NOT EXISTS idx_import_record_document_run
    ON import_record(document_id, parse_run_id);

CREATE TABLE IF NOT EXISTS imported_rule (
    overlay_seq            INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id                TEXT NOT NULL,
    profile                TEXT NOT NULL CHECK (profile IN ('course','personal')),
    source_record_id       TEXT NOT NULL REFERENCES import_record(record_id),
    rule_version           TEXT NOT NULL,
    payload_json           TEXT NOT NULL,
    payload_hash           TEXT NOT NULL,
    supersedes_overlay_seq INTEGER REFERENCES imported_rule(overlay_seq),
    status                 TEXT NOT NULL CHECK (status IN ('active','superseded')),
    confirmed_by           TEXT NOT NULL,
    confirmed_at           TEXT NOT NULL,
    UNIQUE(profile, rule_id, rule_version)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_imported_rule_one_active
    ON imported_rule(profile, rule_id) WHERE status='active';
CREATE INDEX IF NOT EXISTS idx_imported_rule_history
    ON imported_rule(profile, rule_id, overlay_seq);

CREATE TABLE IF NOT EXISTS initialization_baseline (
    baseline_id       TEXT PRIMARY KEY,
    batch_key         TEXT NOT NULL UNIQUE REFERENCES batch(batch_key),
    profile           TEXT NOT NULL CHECK (profile IN ('course','personal')),
    status            TEXT NOT NULL CHECK (status IN ('established','blocked')),
    schema_version    TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    payload_hash      TEXT NOT NULL,
    verification_json TEXT NOT NULL,
    blocking_reason   TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
