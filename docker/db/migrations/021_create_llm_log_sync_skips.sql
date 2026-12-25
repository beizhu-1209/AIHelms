-- LLM 日志同步时因数据异常（字段超长、编码错误等）无法入库而跳过的记录，供排查。
-- 同一 request_id 再次失败时更新原因与时间。
CREATE TABLE IF NOT EXISTS aihelms.llm_log_sync_skips (
    request_id VARCHAR(500) PRIMARY KEY,
    reason TEXT NOT NULL,
    skipped_at TIMESTAMPTZ DEFAULT NOW()
);
