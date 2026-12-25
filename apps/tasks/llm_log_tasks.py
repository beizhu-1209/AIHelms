"""LLM 调用日志同步与清理。

从 LiteLLM 的 `public.LiteLLM_SpendLogs` 表增量拉取调用记录，
关联反查（user / ai_key / deployment），算 internal_cost，
调用信息写 `aihelms.llm_call_logs`、正文写 `aihelms.llm_call_contents`，
按 request_id 去重。
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from celery_app import celery_app
from core.config import settings
from core.database import get_worker_engine, get_worker_session_factory
from models.db import (
    LlmCallContent,
    LlmCallLog,
    LlmLogSyncSkip,
    ModelDeployment,
    SyncState,
)
from tasks.llm_log_rows import (
    LookupCache,
    SpendLogRecord,
    build_record,
    calc_costs,
    load_lookup_cache,
)
from tasks.llm_log_rows import as_utc_datetime as _as_utc_datetime

logger = logging.getLogger(__name__)

SPEND_LOG_BATCH_SIZE = 1000
SPEND_LOG_MAX_BATCHES_PER_RUN = 50
# 单次提交的行数；某批失败时只有这一小批降级逐条写入
WRITE_CHUNK_SIZE = 100
# 同步与对账共用一把锁：两者都向同一批 request_id 插入，并发会在唯一约束上互相等待
SYNC_LOCK_KEY = 2026012901
# SQLSTATE 22（数据异常）与 23（约束冲突）只影响单条记录，其余视为整体故障
DATA_ERROR_CLASSES = ("22", "23")


def _run_async(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@celery_app.task(name="llm_log.sync")
def sync_llm_logs() -> None:
    _run_async(_sync())


@celery_app.task(name="llm_log.cleanup")
def cleanup_llm_logs() -> None:
    _run_async(_cleanup())


@celery_app.task(name="llm_log.recalc_cost")
def recalc_llm_cost(batch_size: int = 1000) -> dict[str, int]:
    return _run_async(_recalc_cost(batch_size))


@celery_app.task(name="llm_log.reconcile")
def reconcile_llm_logs() -> None:
    _run_async(_reconcile())


@asynccontextmanager
async def _sync_lock() -> AsyncIterator[bool]:
    """会话级咨询锁：拿不到说明上一轮还在跑，本轮直接跳过。连接断开时锁自动释放。"""
    async with get_worker_engine().connect() as conn:
        result = await conn.execute(
            text("SELECT pg_try_advisory_lock(:k)"), {"k": SYNC_LOCK_KEY}
        )
        locked = bool(result.scalar())
        try:
            yield locked
        finally:
            if locked:
                await conn.execute(
                    text("SELECT pg_advisory_unlock(:k)"), {"k": SYNC_LOCK_KEY}
                )
            await conn.commit()


def _to_utc_naive(value: datetime) -> datetime:
    if value.tzinfo:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _max_spend_cursor(rows) -> tuple[datetime, str] | None:
    """取本批最大的 (cursor_time, request_id) 复合游标。

    行按 (cursor_time, request_id) 升序返回，但仍显式取最大值，
    不依赖调用方保证顺序。
    """
    max_cursor = None
    for row in rows:
        cursor_time = _as_utc_datetime(row[11]) or _as_utc_datetime(row[10])
        request_id = row[0]
        if not cursor_time or not request_id:
            continue
        candidate = (cursor_time, request_id)
        if max_cursor is None or candidate > max_cursor:
            max_cursor = candidate
    return max_cursor


async def _ensure_spend_logs_cursor_index(session: AsyncSession) -> None:
    await session.execute(
        text(
            'CREATE INDEX IF NOT EXISTS "LiteLLM_SpendLogs_cursorTime_request_id_idx" '
            'ON public."LiteLLM_SpendLogs" '
            '(COALESCE("endTime", "startTime"), request_id)'
        )
    )


async def _spend_log_model_id_select(
    session: AsyncSession, table_alias: str = ""
) -> str:
    prefix = f"{table_alias}." if table_alias else ""
    if await _spend_logs_has_column(session, "model_id"):
        return f"{prefix}model_id AS spend_log_model_id"
    return "NULL AS spend_log_model_id"

async def _spend_logs_has_column(session: AsyncSession, column_name: str) -> bool:
    result = await session.execute(
        text(
            "SELECT 1 "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' "
            "  AND table_name = 'LiteLLM_SpendLogs' "
            "  AND column_name = :column_name "
            "LIMIT 1"
        ),
        {"column_name": column_name},
    )
    return result.scalar_one_or_none() is not None


_SPEND_LOG_COLUMNS = (
    'request_id, api_key, "user", model, custom_llm_provider, '
    "call_type, spend, total_tokens, prompt_tokens, completion_tokens, "
    '"startTime", "endTime", "completionStartTime", '
    "session_id, status, metadata, mcp_namespaced_tool_name, "
    "messages, response, proxy_server_request, request_tags, "
)
_NON_LLM_CALL_FILTER = (
    "(mcp_namespaced_tool_name IS NULL OR mcp_namespaced_tool_name = '') "
    "AND COALESCE(call_type, '') NOT IN ("
    "'list_mcp_tools', 'list_mcp_tool', 'mcp_list_tools', 'mcp_list_tool') "
)


async def _sync() -> None:
    """从 LiteLLM SpendLogs 增量拉取 LLM 调用记录。"""
    try:
        async with _sync_lock() as locked:
            if not locked:
                logger.info("llm log sync skipped: previous run still in progress")
                return
            async with get_worker_session_factory()() as session:
                await _sync_batches(session)
    except Exception:  # noqa: BLE001
        logger.error("failed to sync llm call logs", exc_info=True)


async def _load_sync_state(session: AsyncSession) -> SyncState:
    sync_state = await session.get(SyncState, "llm_logs")
    if sync_state is None:
        sync_state = SyncState(
            key="llm_logs",
            last_sync_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        session.add(sync_state)
        await session.flush()
    return sync_state


async def _sync_batches(session: AsyncSession) -> None:
    await _ensure_spend_logs_cursor_index(session)
    await session.commit()
    sync_state = await _load_sync_state(session)
    cache = await load_lookup_cache(session)
    cursor_condition = (
        'AND (COALESCE("endTime", "startTime"), request_id) '
        "> (:last_time, :last_request_id) "
    )
    query = text(
        f"SELECT {_SPEND_LOG_COLUMNS}{await _spend_log_model_id_select(session)} "
        'FROM public."LiteLLM_SpendLogs" '
        f"WHERE {_NON_LLM_CALL_FILTER}{cursor_condition}"
        'ORDER BY COALESCE("endTime", "startTime") ASC, request_id ASC '
        "LIMIT :batch_size"
    )
    total_inserted = total_scanned = 0
    for _ in range(SPEND_LOG_MAX_BATCHES_PER_RUN):
        params: dict[str, object] = {
            "last_time": _to_utc_naive(sync_state.last_sync_at),
            "last_request_id": sync_state.last_request_id or "",
            "batch_size": SPEND_LOG_BATCH_SIZE,
        }
        rows = (await session.execute(query, params)).fetchall()
        if not rows:
            break
        for start in range(0, len(rows), WRITE_CHUNK_SIZE):
            chunk = rows[start : start + WRITE_CHUNK_SIZE]
            previous_cursor = (
                sync_state.last_sync_at,
                sync_state.last_request_id or "",
            )
            next_cursor = _max_spend_cursor(chunk)
            if next_cursor is None or next_cursor <= previous_cursor:
                logger.error(
                    "llm log sync cursor did not advance, aborting run: "
                    "cursor=%s scanned=%d",
                    previous_cursor[0].isoformat(),
                    len(chunk),
                )
                return
            total_inserted += await _upsert_spend_log_rows(session, chunk, cache)
            total_scanned += len(chunk)
            # 每 100 条的数据与该组最后游标同一事务提交。
            # 后续组失败时，已提交组不回滚且下轮从准确断点继续。
            sync_state.last_sync_at, sync_state.last_request_id = next_cursor
            await session.commit()
        if len(rows) < SPEND_LOG_BATCH_SIZE:
            break
    if total_scanned:
        logger.info(
            "synced %d llm call logs (scanned %d)", total_inserted, total_scanned
        )


async def _reconcile() -> None:
    """对账兜底同步近 30 天漏掉的 LLM 调用日志。"""
    try:
        async with _sync_lock() as locked:
            if not locked:
                logger.info("llm log reconcile skipped: sync in progress")
                return
            async with get_worker_session_factory()() as session:
                await _reconcile_missing(session)
    except Exception:  # noqa: BLE001
        logger.error("failed to reconcile llm call logs", exc_info=True)


async def _reconcile_missing(session: AsyncSession) -> None:
    await _ensure_spend_logs_cursor_index(session)
    await session.commit()
    start_time = datetime.now(timezone.utc) - timedelta(days=30)
    model_id_select = await _spend_log_model_id_select(session)
    rows = (
        await session.execute(
            text(
                f"SELECT {_SPEND_LOG_COLUMNS}{model_id_select} "
                'FROM public."LiteLLM_SpendLogs" s '
                f'WHERE s."startTime" >= :start_time AND {_NON_LLM_CALL_FILTER}'
                "AND NOT EXISTS (SELECT 1 FROM aihelms.llm_call_logs l "
                "WHERE l.request_id = s.request_id) "
                'ORDER BY s."endTime" DESC, s.request_id DESC LIMIT :batch_size'
            ),
            {
                "start_time": _to_utc_naive(start_time),
                "batch_size": SPEND_LOG_BATCH_SIZE,
            },
        )
    ).fetchall()
    if not rows:
        return
    cache = await load_lookup_cache(session)
    inserted = await _upsert_spend_log_rows(session, rows, cache)
    await session.commit()
    logger.info("reconciled %d llm call logs (scanned %d)", inserted, len(rows))


async def _upsert_spend_log_rows(
    session: AsyncSession, rows, cache: LookupCache | None = None
) -> int:
    """写入一批 SpendLogs，调用信息与正文在同一事务内，不提交。"""
    cache = cache or await load_lookup_cache(session)
    records = [await build_record(session, cache, row) for row in rows if row[0]]
    inserted = 0
    for start in range(0, len(records), WRITE_CHUNK_SIZE):
        chunk = records[start : start + WRITE_CHUNK_SIZE]
        inserted += await _write_chunk(session, chunk)
    return inserted


def _is_data_error(error: DBAPIError) -> bool:
    sqlstate = getattr(error.orig, "sqlstate", None) or ""
    return sqlstate.startswith(DATA_ERROR_CLASSES)


async def _write_chunk(session: AsyncSession, records: list[SpendLogRecord]) -> int:
    """整批写入；数据类错误时降级逐条，定位并跳过出错的那条。整体性故障直接抛出放弃本轮。"""
    try:
        async with session.begin_nested():
            return await _insert_records(session, records)
    except DBAPIError as error:
        if not _is_data_error(error) or len(records) == 1:
            raise
    inserted = 0
    for record in records:
        try:
            async with session.begin_nested():
                inserted += await _insert_records(session, [record])
        except DBAPIError as error:
            if not _is_data_error(error):
                raise
            await _record_skip(session, record.request_id, error)
    return inserted


async def _insert_records(session: AsyncSession, records: list[SpendLogRecord]) -> int:
    result = await session.execute(
        insert(LlmCallLog)
        .values([record.log_values for record in records])
        .on_conflict_do_nothing(index_elements=["request_id"])
        .returning(LlmCallLog.id, LlmCallLog.request_id)
    )
    ids = {request_id: log_id for log_id, request_id in result.all()}
    contents = []
    for record in records:
        log_id = ids.pop(record.request_id, None)
        if log_id is not None:
            contents.append({"id": log_id, **record.content_values})
    if contents:
        await session.execute(insert(LlmCallContent).values(contents))
    return len(contents)


async def _record_skip(
    session: AsyncSession, request_id: str, error: DBAPIError
) -> None:
    reason = str(error.orig).splitlines()[0][:1000]
    logger.error("llm log skipped: request_id=%s reason=%s", request_id, reason)
    await session.execute(
        insert(LlmLogSyncSkip)
        .values(request_id=request_id, reason=reason)
        .on_conflict_do_update(
            index_elements=["request_id"],
            set_={"reason": reason, "skipped_at": datetime.now(timezone.utc)},
        )
    )


async def _recalc_cost(batch_size: int) -> dict[str, int]:
    """按当前定价重算成本。cache token 取已落库的列；部署已不存在的日志保留原成本。"""
    processed = updated = last_id = 0
    async with get_worker_session_factory()() as session:
        while True:
            rows = (
                await session.execute(
                    select(LlmCallLog, ModelDeployment)
                    .outerjoin(
                        ModelDeployment,
                        ModelDeployment.id == LlmCallLog.deployment_id,
                    )
                    .where(LlmCallLog.id > last_id)
                    .order_by(LlmCallLog.id)
                    .limit(batch_size)
                )
            ).all()
            if not rows:
                break
            for log, deployment in rows:
                last_id = log.id
                processed += 1
                if deployment is None:
                    logger.warning(
                        "llm cost kept, deployment missing: log_id=%s deployment_id=%s",
                        log.id,
                        log.deployment_id,
                    )
                    continue
                log.internal_cost, log.external_cost = calc_costs(
                    deployment,
                    log.prompt_tokens,
                    log.completion_tokens,
                    log.cache_read_tokens,
                    log.cache_creation_tokens,
                )
                updated += 1
            await session.commit()
    logger.info("recalculated %d llm costs (processed %d)", updated, processed)
    return {"processed": processed, "updated": updated}


async def _cleanup() -> None:
    """按 LLM_LOG_RETENTION_DAYS 配置清理过期调用信息，0 = 不清理。

    调用内容表的清理由归档任务负责，此处不处理。
    """
    retention_days = settings.llm_log_retention_days
    if retention_days <= 0:
        logger.info("llm log retention disabled, skip cleanup")
        return
    before = datetime.now(timezone.utc) - timedelta(days=retention_days)
    try:
        async with get_worker_session_factory()() as session:
            result = await session.execute(
                delete(LlmCallLog).where(LlmCallLog.started_at < before)
            )
            await session.commit()
        logger.info(
            "cleaned llm call logs before %s, deleted=%s",
            before.isoformat(),
            result.rowcount or 0,
        )
    except Exception:  # noqa: BLE001
        logger.error("failed to cleanup llm call logs", exc_info=True)
