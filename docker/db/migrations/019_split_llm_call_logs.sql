-- LLM 调用日志拆表由 docker/db/split-llm-logs.sh 在停机窗口执行。
-- 使用可执行空块避免 asyncpg 执行纯注释文件时报错；拆表脚本另写 `019_split_llm_call_logs_done` 完成记录，
-- 不依赖本迁移记录判断数据搬迁是否完成。详见 docs/UPGRADE-0.1.29.md。
DO $$
BEGIN
    NULL;
END
$$;
