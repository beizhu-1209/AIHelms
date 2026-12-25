-- LLM 客户端识别规则。同步任务按 priority 升序匹配，命中即停；均未命中归为「其他」。
-- match_source: user_agent 匹配 request_tags 中的 User-Agent；reported_client 匹配客户端上报的
-- metadata.spend_logs_metadata.client。version_pattern 第一个捕获组为版本号，取不到则为空。
-- client_type 为明确识别到的形态（cli / desktop）；无法判断时为空。
-- 规则调整只影响之后同步的日志，历史日志不重算。内置规则与 init.sql 保持一致。
CREATE TABLE IF NOT EXISTS aihelms.llm_client_rules (
    id BIGSERIAL PRIMARY KEY,
    client VARCHAR(64) NOT NULL,
    client_type VARCHAR(16),
    match_source VARCHAR(20) NOT NULL DEFAULT 'user_agent',
    pattern VARCHAR(255) NOT NULL,
    version_pattern VARCHAR(255),
    priority INT NOT NULL DEFAULT 100,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (client, match_source)
);
ALTER TABLE aihelms.llm_client_rules
    ADD COLUMN IF NOT EXISTS client_type VARCHAR(16);
ALTER TABLE aihelms.llm_client_rules ALTER COLUMN client_type DROP DEFAULT;
ALTER TABLE aihelms.llm_client_rules ALTER COLUMN client_type DROP NOT NULL;

INSERT INTO aihelms.llm_client_rules (client, client_type, match_source, pattern, version_pattern, priority) VALUES
    ('AIHelms Desktop', 'desktop', 'reported_client', '^AI ?Helms Desktop', '^AI ?Helms Desktop[ /]+v?(\d[0-9A-Za-z.+-]*)', 10),
    ('Codex Desktop', 'desktop', 'user_agent', 'codex[ _-]?desktop', '^codex[ _-]?desktop/v?(\d[0-9A-Za-z.+-]*)', 20),
    ('Codex CLI', 'cli', 'user_agent', 'codex', '^codex[0-9A-Za-z_-]*/v?(\d[0-9A-Za-z.+-]*)', 21),
    ('Claude Desktop', 'desktop', 'user_agent', 'claude[ _-]?desktop', '^claude[ _-]?desktop/v?(\d[0-9A-Za-z.+-]*)', 30),
    ('Claude CLI', 'cli', 'user_agent', 'claude', '^claude[0-9A-Za-z_-]*/v?(\d[0-9A-Za-z.+-]*)', 31),
    ('DeepSeek Harness', NULL, 'user_agent', 'deepseek-harness', '^deepseek-harness/v?(\d[0-9A-Za-z.+-]*)', 40),
    ('WorkBuddy', NULL, 'user_agent', 'workbuddy', '^workbuddy/v?(\d[0-9A-Za-z.+-]*)', 50),
    ('Zcode', NULL, 'user_agent', 'zcode', '^zcode/v?(\d[0-9A-Za-z.+-]*)', 60),
    ('OpenCode', NULL, 'user_agent', 'opencode', '^opencode/(?:[a-z]+/)?v?(\d[0-9A-Za-z.+-]*)', 70),
    ('PI', NULL, 'user_agent', '(^|[/\s_-])pi([/\s_-]|$)', '^pi/v?(\d[0-9A-Za-z.+-]*)', 80)
ON CONFLICT (client, match_source) DO NOTHING;

-- 仅校正内置规则的形态，非内置规则保持原值。
UPDATE aihelms.llm_client_rules
SET client_type = CASE client
    WHEN 'AIHelms Desktop' THEN 'desktop'
    WHEN 'Codex Desktop' THEN 'desktop'
    WHEN 'Codex CLI' THEN 'cli'
    WHEN 'Claude Desktop' THEN 'desktop'
    WHEN 'Claude CLI' THEN 'cli'
    ELSE NULL
END,
    updated_at = NOW()
WHERE (client, match_source) IN (
    ('AIHelms Desktop', 'reported_client'),
    ('Codex Desktop', 'user_agent'),
    ('Codex CLI', 'user_agent'),
    ('Claude Desktop', 'user_agent'),
    ('Claude CLI', 'user_agent'),
    ('DeepSeek Harness', 'user_agent'),
    ('WorkBuddy', 'user_agent'),
    ('Zcode', 'user_agent'),
    ('OpenCode', 'user_agent'),
    ('PI', 'user_agent')
);
