#!/usr/bin/env bash
# AIHelms 0.1.29 升级：LLM 调用日志拆表
#
# 把 aihelms.llm_call_logs 拆成调用信息（llm_call_logs）与调用内容（llm_call_contents）两张表。
# 需在部署目录下保留本脚本路径 docker/db/split-llm-logs.sh，任意目录执行均可。
#
#   bash docker/db/split-llm-logs.sh               # 不迁移历史来源 IP（默认，速度快）
#   bash docker/db/split-llm-logs.sh --with-ip     # 同时迁移历史来源 IP（需读取历史 metadata，慢一个数量级）
#
# 新同步的日志始终写入来源 IP，与本参数无关。
# 前提：db 在运行，aihelms 已停止（docker compose stop aihelms）。
# 中断后重新执行会从中断处继续，已搬迁的数据不会重复处理。详见 docs/UPGRADE-0.1.29.md。
set -Eeuo pipefail

cd "$(dirname "$0")/../.."

STEP=0
TOTAL_STEPS=6
BATCH_SIZE=50000
# 每条调用信息 + 索引的磁盘占用估算（字节），与升级文档步骤一一致
BYTES_PER_ROW=1200
# 估算吞吐（行/秒），NVMe 实测（45 万行 / 13 GB）：不读 metadata 约 10 万行/秒，读 metadata 约 1 万行/秒
ROWS_PER_SECOND=100000
ROWS_PER_SECOND_WITH_IP=10000
FIXED_SECONDS=15  # 7 个索引逐个启动与核对的固定开销
MIGRATION_VERSION=019_split_llm_call_logs
LOCK_KEY=20260129
SPLIT_DONE_VERSION=019_split_llm_call_logs_done
# 首次搬迁时记录所选模式，续跑必须一致，避免一半数据带 IP 一半不带
IP_MODE_PREFIX=019_split_llm_call_logs_ip_
WITH_IP=0

case "${1:-}" in
    "") ;;
    --with-ip) WITH_IP=1 ;;
    *) printf '用法: bash docker/db/split-llm-logs.sh [--with-ip]\n' >&2; exit 2 ;;
esac

info() { printf '\033[36m  %s\033[0m\n' "$*"; }
ok() { printf '\033[32m  ✔ %s\033[0m\n' "$*"; }
warn() { printf '\033[33m  ! %s\033[0m\n' "$*"; }
die() { printf '\033[31m  ✘ %s\033[0m\n' "$*" >&2; exit 1; }
step() { STEP=$((STEP + 1)); printf '\n\033[1m[%d/%d] %s\033[0m\n' "$STEP" "$TOTAL_STEPS" "$*"; }
confirm() { local answer; read -r -p "  $1 [y/N] " answer; [[ "$answer" =~ ^[Yy]$ ]]; }

env_get() {
    local value
    value=$(grep -E "^$1=" .env | tail -1 | cut -d= -f2- | tr -d '\r' || true)
    value="${value%\"}"
    value="${value#\"}"
    echo "${value:-$2}"
}

[[ -f docker-compose.yml ]] || die "未找到 docker-compose.yml，请确认脚本位于部署目录的 docker/db/ 下"
[[ -f .env ]] || die "未找到 .env，请在部署目录执行"

DB_USER=$(env_get POSTGRES_USER aihelms)
DB_NAME=$(env_get POSTGRES_DB aihelms)

psql_db() { docker compose exec -T db psql -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1 -q -At "$@"; }
sql_value() { psql_db <<<"$1"; }

format_duration() {
    local seconds=$1
    if ((seconds < 60)); then echo "${seconds} 秒"
    elif ((seconds < 3600)); then echo "$((seconds / 60)) 分钟"
    else echo "$((seconds / 3600)) 小时 $((seconds % 3600 / 60)) 分钟"; fi
}

render_progress() {
    local done=$1 total=$2 label=$3 percent bar rest elapsed=$((SECONDS - PROGRESS_START)) remain=""
    percent=$((total > 0 ? done * 100 / total : 100))
    ((percent <= 100)) || percent=100
    if ((done > 0 && done < total && elapsed > 0)); then
        remain="  剩余约 $(format_duration $(((total - done) * elapsed / done)))"
    fi
    printf -v bar '%*s' $((percent * 25 / 100)) ''
    printf -v rest '%*s' $((25 - percent * 25 / 100)) ''
    printf '\r\033[K  [%s%s] %3d%%  %s  用时 %02d:%02d%s' "${bar// /█}" "${rest// /░}" \
        "$percent" "$label" $((elapsed / 60)) $((elapsed % 60)) "$remain"
}

table_exists() {
    [[ "$(sql_value "SELECT to_regclass('aihelms.$1') IS NOT NULL")" == "t" ]]
}

INDEX_DDL=(
    "llm_call_logs_request_id_key|ALTER TABLE aihelms.llm_call_logs ADD CONSTRAINT llm_call_logs_request_id_key UNIQUE (request_id)"
    "idx_llm_logs_started_at|CREATE INDEX idx_llm_logs_started_at ON aihelms.llm_call_logs (started_at DESC)"
    "idx_llm_logs_user|CREATE INDEX idx_llm_logs_user ON aihelms.llm_call_logs (user_id)"
    "idx_llm_logs_ai_key|CREATE INDEX idx_llm_logs_ai_key ON aihelms.llm_call_logs (ai_key_id)"
    "idx_llm_logs_model|CREATE INDEX idx_llm_logs_model ON aihelms.llm_call_logs (model)"
    "idx_llm_logs_status|CREATE INDEX idx_llm_logs_status ON aihelms.llm_call_logs (status)"
    "idx_llm_logs_client|CREATE INDEX idx_llm_logs_client ON aihelms.llm_call_logs (client)"
)

index_exists() {
    [[ "$(sql_value "SELECT count(*) FROM pg_indexes WHERE schemaname = 'aihelms' AND tablename = 'llm_call_logs' AND indexname = '$1'")" == "1" ]]
}

split_marked_done() {
    [[ "$(sql_value "SELECT count(*) FROM aihelms.schema_migrations WHERE version = '$SPLIT_DONE_VERSION'")" == "1" ]]
}

# 019 是占位迁移，可能在启动时被写入，不能证明数据已搬迁；使用脚本专属记录标记完成。
split_finished() {
    table_exists llm_call_contents || return 1
    local entry
    for entry in "${INDEX_DDL[@]}"; do
        index_exists "${entry%%|*}" || return 1
    done
    split_marked_done
}

check_environment() {
    step "检查环境"
    docker compose ps --services --status running </dev/null | grep -qx db || die "db 服务未运行，请先执行 docker compose up -d db"
    if docker compose ps --services --status running </dev/null | grep -qx aihelms; then
        die "aihelms 仍在运行，请先执行 docker compose stop aihelms"
    fi
    table_exists llm_call_logs || table_exists llm_call_contents || die "数据库 $DB_NAME 中没有 aihelms.llm_call_logs，请确认 .env 的 POSTGRES_DB"
    if split_finished; then
        ok "已完成拆表，无需重复执行。运行 docker compose up -d 启动服务"
        exit 0
    fi
    ok "数据库: $DB_NAME"
}

# 行数估算取统计信息，避免几亿行时为显示进度反复全表计数
estimated_rows() {
    local estimate
    estimate=$(sql_value "SELECT greatest(reltuples, 0)::bigint FROM pg_class WHERE oid = 'aihelms.$1'::regclass")
    ((estimate > 0)) || estimate=$(sql_value "SELECT count(*) FROM aihelms.$1")
    echo "$estimate"
}

show_estimate() {
    local source_table=llm_call_logs total need avail
    table_exists llm_call_contents && source_table=llm_call_contents
    total=$(estimated_rows "$source_table")
    need=$((total * BYTES_PER_ROW))
    avail=$(docker compose exec -T db df -Pk /var/lib/postgresql/data </dev/null 2>/dev/null | awk 'NR == 2 { print $4 * 1024 }' || true)
    info "日志条数: $total"
    info "需预留磁盘: $(numfmt --to=iec "$need")  当前可用: $([[ "$avail" =~ ^[0-9]+$ ]] && numfmt --to=iec "$avail" || echo 未知)"
    local rate=$ROWS_PER_SECOND
    ((WITH_IP)) && rate=$ROWS_PER_SECOND_WITH_IP
    info "历史来源 IP: $( ((WITH_IP)) && echo 迁移 || echo 不迁移（仅新日志记录 IP，如需迁移请加 --with-ip）)"
    info "预估耗时: $(format_duration $((total / rate + FIXED_SECONDS)))（NVMe 参考值，机械盘或网络存储会慢数倍）"
    if [[ "$avail" =~ ^[0-9]+$ ]] && ((avail < need)); then
        die "磁盘可用空间不足，请清理后再执行"
    fi
    warn "执行期间管理后台和用户端无法访问，AI 调用不受影响"
    confirm "确认开始拆表？" || die "已取消"
}

# 老表改名为内容表并新建调用信息表；全部在一个事务内，要么全做要么全不做
SQL_RENAME=$(cat <<'SQL'
SET client_min_messages = warning;
BEGIN;
ALTER TABLE aihelms.llm_call_logs ADD COLUMN IF NOT EXISTS client VARCHAR(64);
ALTER TABLE aihelms.llm_call_logs ADD COLUMN IF NOT EXISTS workspace VARCHAR(255);
ALTER TABLE aihelms.llm_call_logs ADD COLUMN IF NOT EXISTS task VARCHAR(255);
ALTER TABLE aihelms.llm_call_logs RENAME TO llm_call_contents;
-- 原表的索引随改名留在内容表上，换名让出 llm_call_logs_* / idx_llm_logs_* 给新表
DO $$
DECLARE
    old_name TEXT;
BEGIN
    FOR old_name IN
        SELECT indexname FROM pg_indexes WHERE schemaname = 'aihelms' AND tablename = 'llm_call_contents'
    LOOP
        IF old_name = 'llm_call_logs_pkey' THEN
            EXECUTE 'ALTER INDEX aihelms.llm_call_logs_pkey RENAME TO llm_call_contents_pkey';
        ELSE
            EXECUTE format('ALTER INDEX aihelms.%I RENAME TO %I', old_name, left(old_name, 56) || '_legacy');
        END IF;
    END LOOP;
END
$$;
ALTER TABLE aihelms.llm_call_contents ALTER COLUMN request_id DROP NOT NULL;
ALTER TABLE aihelms.llm_call_contents ALTER COLUMN model DROP NOT NULL;
ALTER TABLE aihelms.llm_call_contents ALTER COLUMN started_at DROP NOT NULL;
CREATE TABLE aihelms.llm_call_logs (
    id BIGINT PRIMARY KEY DEFAULT nextval('aihelms.llm_call_logs_id_seq'),
    request_id VARCHAR(500) NOT NULL,
    user_id BIGINT,
    ai_key_id BIGINT,
    deployment_id BIGINT,
    model VARCHAR(128) NOT NULL,
    provider VARCHAR(50),
    call_type VARCHAR(50),
    status VARCHAR(20),
    prompt_tokens INT DEFAULT 0,
    completion_tokens INT DEFAULT 0,
    total_tokens INT DEFAULT 0,
    cache_read_tokens INT DEFAULT 0,
    cache_creation_tokens INT DEFAULT 0,
    external_cost NUMERIC(12,6) DEFAULT 0,
    internal_cost NUMERIC(12,6) DEFAULT 0,
    duration_ms INT,
    ttft_ms INT,
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    session_id VARCHAR(100),
    client VARCHAR(64),
    client_version VARCHAR(64),
    requester_ip_address VARCHAR(64),
    workspace VARCHAR(255),
    task VARCHAR(255),
    error_message TEXT,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);
-- 序列归属转到新表，日后删除内容表不会连带删掉序列
ALTER SEQUENCE aihelms.llm_call_logs_id_seq OWNED BY aihelms.llm_call_logs.id;
COMMIT;
SQL
)

# 首次搬迁前记录 IP 模式；续跑时参数必须与首次一致
lock_ip_mode() {
    local recorded
    recorded=$(sql_value "SELECT substring(version FROM length('$IP_MODE_PREFIX') + 1) FROM aihelms.schema_migrations WHERE version LIKE '${IP_MODE_PREFIX}%' LIMIT 1")
    if [[ -z "$recorded" ]]; then
        psql_db <<<"INSERT INTO aihelms.schema_migrations (version) VALUES ('${IP_MODE_PREFIX}${WITH_IP}') ON CONFLICT (version) DO NOTHING;"
        return 0
    fi
    [[ "$recorded" == "$WITH_IP" ]] && return 0
    if [[ "$recorded" == "1" ]]; then
        die "上次执行使用了 --with-ip，续跑请保持一致：bash docker/db/split-llm-logs.sh --with-ip"
    fi
    die "上次执行未使用 --with-ip，续跑请保持一致：bash docker/db/split-llm-logs.sh"
}

prepare_tables() {
    step "变更表结构"
    if table_exists llm_call_contents; then
        ok "表结构已变更（上次执行中断，继续）"
        return 0
    fi
    psql_db <<<"$SQL_RENAME"
    ok "原表已改名为 llm_call_contents，已新建 llm_call_logs"
}

record_ip_mode() {
    lock_ip_mode
    ok "历史来源 IP：$( ((WITH_IP)) && echo 迁移 || echo 不迁移)"
}

# 主键索引在搬迁前就存在，用于按 id 续跑；其余索引搬迁完成后再建，避免逐行维护。
# 客户端取值按 0.1.29 规范名归并（与 020 内置规则一致），AIHelms Desktop 的版本号拆入 client_version；
# cache token、成本原样复制；来源 IP 仅在 --with-ip 时从历史 metadata 提取。
# 读取 metadata 会解压 TOAST，耗时约为不读时的 10 倍，因此默认不读。
copy_batch() {
    psql_db -v from_id="$1" -v to_id="$2" -v with_ip="$WITH_IP" <<'SQL'
WITH inserted AS (
INSERT INTO aihelms.llm_call_logs (
    id, request_id, user_id, ai_key_id, deployment_id, model, provider, call_type, status,
    prompt_tokens, completion_tokens, total_tokens, cache_read_tokens, cache_creation_tokens,
    external_cost, internal_cost, duration_ms, ttft_ms, started_at, ended_at, session_id,
    client, client_version, requester_ip_address, workspace, task, error_message, synced_at
)
SELECT
    c.id, c.request_id, c.user_id, c.ai_key_id, c.deployment_id, c.model, c.provider, c.call_type,
    c.status, c.prompt_tokens, c.completion_tokens, c.total_tokens, c.cache_read_tokens,
    c.cache_creation_tokens, c.external_cost, c.internal_cost, c.duration_ms, c.ttft_ms,
    c.started_at, c.ended_at, c.session_id,
    CASE
        WHEN lower(c.client) IN ('deepseek harness', 'dsh') THEN 'DeepSeek Harness'
        WHEN lower(c.client) = 'workbuddy' THEN 'WorkBuddy'
        WHEN lower(c.client) = 'codex desktop' THEN 'Codex Desktop'
        WHEN lower(c.client) IN ('codex', 'codex cli') THEN 'Codex CLI'
        WHEN lower(c.client) = 'claude desktop' THEN 'Claude Desktop'
        WHEN lower(c.client) IN ('claude', 'claude cli') THEN 'Claude CLI'
        WHEN lower(c.client) = 'opencode' THEN 'OpenCode'
        WHEN lower(c.client) = 'zcode' THEN 'Zcode'
        WHEN lower(c.client) = 'pi' THEN 'PI'
        WHEN c.client ~* '^AI ?Helms Desktop' THEN 'AIHelms Desktop'
        ELSE c.client
    END,
    left(substring(c.client FROM '(?i)^AI ?Helms Desktop[ /]+v?(\d[0-9A-Za-z.+-]*)'), 64),
    CASE WHEN :with_ip = 1
         THEN left(nullif(btrim(c.metadata->>'requester_ip_address'), ''), 64) END,
    c.workspace, c.task, c.error_message, c.synced_at
FROM aihelms.llm_call_contents c
WHERE c.id > :from_id AND c.id <= :to_id AND c.request_id IS NOT NULL
ORDER BY c.id
RETURNING 1
)
SELECT count(*) FROM inserted;
SQL
}

copy_rows() {
    local max_id done_id total copied=0 batch_end
    step "搬迁调用信息"
    max_id=$(sql_value "SELECT coalesce(max(id), 0) FROM aihelms.llm_call_contents")
    done_id=$(sql_value "SELECT coalesce(max(id), 0) FROM aihelms.llm_call_logs")
    total=$(estimated_rows llm_call_contents)
    if ((done_id > 0)); then
        copied=$(estimated_rows llm_call_logs)
        info "从上次中断处继续（id > $done_id）"
    fi
    PROGRESS_START=$SECONDS
    while ((done_id < max_id)); do
        batch_end=$((done_id + BATCH_SIZE))
        copied=$((copied + $(copy_batch "$done_id" "$batch_end")))
        done_id=$batch_end
        ((copied <= total)) || total=$copied
        render_progress "$copied" "$total" "约 $copied/$total 条"
    done
    render_progress 1 1 "搬迁完成"
    printf '\n'
    ok "调用信息搬迁完成"
}

# 后台建索引，前台每秒读取 pg_stat_progress_create_index 刷新进度
build_index() {
    local name=$1 ddl=$2 label=$3 pid blocks_done blocks_total phase
    psql_db <<<"SET maintenance_work_mem = '1GB'; $ddl;" &
    pid=$!
    while kill -0 "$pid" 2>/dev/null; do
        # 索引刚建完时查询返回空行，read 失败属正常，不能让 set -e 中断脚本
        IFS='|' read -r phase blocks_done blocks_total < <(sql_value "
            SELECT phase, blocks_done, blocks_total FROM pg_stat_progress_create_index p
            JOIN pg_class c ON c.oid = p.relid WHERE c.relname = 'llm_call_logs' LIMIT 1" || true) || true
        render_progress "${blocks_done:-0}" "$(( ${blocks_total:-0} > 0 ? blocks_total : 1 ))" "$label ${phase:-准备中}"
        sleep 1
    done
    wait "$pid" || die "索引 $name 创建失败，排查后重新执行本脚本会从此处继续"
    render_progress 1 1 "$label"
    printf '\n'
}

build_indexes() {
    local index_total=${#INDEX_DDL[@]} position=0 entry name ddl
    step "重建索引"
    for entry in "${INDEX_DDL[@]}"; do
        position=$((position + 1))
        name=${entry%%|*}
        ddl=${entry#*|}
        if index_exists "$name"; then
            ok "($position/$index_total) $name 已存在"
            continue
        fi
        PROGRESS_START=$SECONDS
        build_index "$name" "$ddl" "($position/$index_total) $name"
    done
    psql_db <<<"ANALYZE aihelms.llm_call_logs;"
    ok "索引重建完成"
}

verify_and_record() {
    local source_rows target_rows
    step "核对数据"
    source_rows=$(sql_value "SELECT count(*) FROM aihelms.llm_call_contents WHERE request_id IS NOT NULL")
    target_rows=$(sql_value "SELECT count(*) FROM aihelms.llm_call_logs")
    [[ "$source_rows" == "$target_rows" ]] || die "行数不一致：调用内容 $source_rows 条，调用信息 $target_rows 条。重新执行本脚本会补齐"
    psql_db <<SQL
BEGIN;
INSERT INTO aihelms.schema_migrations (version) VALUES ('$MIGRATION_VERSION') ON CONFLICT (version) DO NOTHING;
INSERT INTO aihelms.schema_migrations (version) VALUES ('$SPLIT_DONE_VERSION') ON CONFLICT (version) DO NOTHING;
COMMIT;
SQL
    ok "两张表各 $target_rows 条，一致"
}

start_services() {
    step "启动服务"
    docker compose up -d </dev/null
    ok "服务已启动"
}

acquire_lock() {
    # 会话级咨询锁防止两个终端同时执行；持锁会话在脚本退出时随协进程结束而释放
    coproc LOCK_SESSION { docker compose exec -T db psql -U "$DB_USER" -d "$DB_NAME" -q -At; }
    printf 'SELECT pg_try_advisory_lock(%s);\n' "$LOCK_KEY" >&"${LOCK_SESSION[1]}"
    local locked
    read -r -t 30 locked <&"${LOCK_SESSION[0]}" || die "无法连接数据库"
    [[ "$locked" == "t" ]] || die "另一个拆表脚本正在执行，请勿重复运行"
}

check_environment
acquire_lock
show_estimate
prepare_tables
record_ip_mode
copy_rows
build_indexes
verify_and_record
start_services
printf '\n\033[32m拆表完成。\033[0m请按 docs/UPGRADE-0.1.29.md 步骤五验证。\n'
