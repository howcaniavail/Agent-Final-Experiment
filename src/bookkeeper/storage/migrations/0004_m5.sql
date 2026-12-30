-- 0004_m5.sql —— M5A：纯追加快照、分录投影与退款勾稽
-- 执行前的历史稳态只读预检及执行后的可验证回填见 storage/migrate.py。
-- 不重建、不删除、不改写 0001—0003 的表或既有分录值。

ALTER TABLE ledger_entry ADD COLUMN origin_period TEXT;
ALTER TABLE ledger_entry ADD COLUMN category_id TEXT;
ALTER TABLE ledger_entry ADD COLUMN recognition_basis TEXT;

ALTER TABLE refund_allocation ADD COLUMN ledger_entry_id TEXT
    REFERENCES ledger_entry(entry_id);

CREATE TABLE IF NOT EXISTS report_snapshot (
    snapshot_id     TEXT PRIMARY KEY,
    period          TEXT NOT NULL,
    profile         TEXT NOT NULL,
    report_kind     TEXT NOT NULL,
    version         TEXT NOT NULL,
    revision        INTEGER NOT NULL,
    content_hash    TEXT NOT NULL,
    payload         TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    UNIQUE(period, profile, report_kind, version, revision)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_allocation_pair
    ON refund_allocation(refund_event_id, original_event_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_allocation_unlinked
    ON refund_allocation(refund_event_id)
    WHERE original_event_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_allocation_entry
    ON refund_allocation(ledger_entry_id)
    WHERE ledger_entry_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_refund_allocation_original
    ON refund_allocation(original_event_id);
CREATE INDEX IF NOT EXISTS idx_ledger_entry_event_version
    ON ledger_entry(event_id, adjustment_version);
CREATE INDEX IF NOT EXISTS idx_ledger_entry_period_type
    ON ledger_entry(accounting_period, entry_type);
