"""LLM 日志拆表后的同步写入测试。

覆盖：调用信息与正文按同一 id 写入两张表；客户端 / 版本 / IP / 工作区 / 任务落列；
单条数据异常时只跳过该条并记录；每 100 条与游标真实提交；上一轮未结束时本轮跳过；
成本重算使用已落库的 cache token，部署缺失时保留原成本。

测试数据带 TEST_PREFIX 标记，teardown 按前缀清理，不触碰真实数据。
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text

from core.database import get_worker_session_factory
from models.db import SyncState
from tasks import llm_log_tasks

TEST_PREFIX = "pytest-split-"
WINDOW_START = datetime(2027, 3, 1, 0, 0, 0, tzinfo=timezone.utc)


def _naive(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


async def _insert_spend_log(session, suffix: str, offset_seconds: int, **fields) -> str:
    request_id = f"{TEST_PREFIX}{suffix}"
    moment = _naive(WINDOW_START + timedelta(seconds=offset_seconds))
    await session.execute(
        text(
            'INSERT INTO public."LiteLLM_SpendLogs" '
            "(request_id, call_type, api_key, spend, total_tokens, prompt_tokens, "
            'completion_tokens, "startTime", "endTime", model, status, metadata, '
            "request_tags, messages, response) "
            "VALUES (:rid, 'acompletion', :api_key, 0, 10, 6, 4, :moment, :moment, "
            ":model, 'success', CAST(:metadata AS jsonb), CAST(:tags AS jsonb), "
            "CAST(:messages AS jsonb), CAST(:response AS jsonb))"
        ),
        {
            "rid": request_id,
            "api_key": f"{TEST_PREFIX}key",
            "moment": moment,
            "model": fields.get("model", "pytest-model"),
            "metadata": json.dumps(fields.get("metadata", {})),
            "tags": json.dumps(fields.get("tags", [])),
            "messages": json.dumps(
                fields.get("messages", [{"role": "user", "content": "hi"}])
            ),
            "response": json.dumps({"choices": []}),
        },
    )
    return request_id


async def _cleanup(session) -> None:
    params = {"p": f"{TEST_PREFIX}%"}
    await session.execute(
        text(
            "DELETE FROM aihelms.llm_call_contents WHERE id IN "
            "(SELECT id FROM aihelms.llm_call_logs WHERE request_id LIKE :p)"
        ),
        params,
    )
    for sql in (
        "DELETE FROM aihelms.llm_call_logs WHERE request_id LIKE :p",
        "DELETE FROM aihelms.llm_log_sync_skips WHERE request_id LIKE :p",
        'DELETE FROM public."LiteLLM_SpendLogs" WHERE request_id LIKE :p',
    ):
        await session.execute(text(sql), params)


@pytest_asyncio.fixture
async def split_env():
    factory = get_worker_session_factory()
    async with factory() as session:
        await _cleanup(session)
        saved = await session.get(SyncState, "llm_logs")
        saved_cursor = (saved.last_sync_at, saved.last_request_id) if saved else None
        cursor = WINDOW_START - timedelta(seconds=1)
        if saved is None:
            session.add(SyncState(key="llm_logs", last_sync_at=cursor))
        else:
            saved.last_sync_at, saved.last_request_id = cursor, None
        await session.commit()

    yield factory

    async with factory() as session:
        await _cleanup(session)
        state = await session.get(SyncState, "llm_logs")
        if saved_cursor is None:
            await session.delete(state)
        else:
            state.last_sync_at, state.last_request_id = saved_cursor
        await session.commit()


async def _fetch_one(factory, sql: str, request_id: str):
    async with factory() as session:
        return (await session.execute(text(sql), {"rid": request_id})).one_or_none()


@pytest.mark.asyncio
async def test_llm_log_sync_writes_info_and_content_with_same_id(split_env):
    metadata = {
        "requester_ip_address": "10.1.2.3",
        "spend_logs_metadata": {
            "client": "AI Helms Desktop 1.0.5",
            "workspace": "工作区A",
            "task": "任务B",
        },
    }
    async with split_env() as session:
        request_id = await _insert_spend_log(session, "both", 0, metadata=metadata)
        await session.commit()

    await llm_log_tasks._sync()

    row = await _fetch_one(
        split_env,
        "SELECT l.client, l.client_version, l.requester_ip_address, "
        "l.workspace, l.task, c.messages, c.metadata->>'requester_ip_address' "
        "FROM aihelms.llm_call_logs l "
        "JOIN aihelms.llm_call_contents c ON c.id = l.id "
        "WHERE l.request_id = :rid",
        request_id,
    )
    assert row is not None, "调用信息与内容未按同一 id 落入两张表"
    expected = ("AIHelms Desktop", "1.0.5", "10.1.2.3", "工作区A", "任务B")
    assert tuple(row[:5]) == expected
    assert row[5] == [{"role": "user", "content": "hi"}]
    assert row[6] == "10.1.2.3"


@pytest.mark.asyncio
async def test_llm_log_sync_identifies_client_from_user_agent(split_env):
    tags = ["User-Agent: opencode", "User-Agent: opencode/latest/2.6.0/desktop"]
    async with split_env() as session:
        request_id = await _insert_spend_log(session, "ua", 0, tags=tags)
        await session.commit()

    await llm_log_tasks._sync()

    row = await _fetch_one(
        split_env,
        "SELECT client, client_version FROM aihelms.llm_call_logs "
        "WHERE request_id = :rid",
        request_id,
    )
    assert tuple(row) == ("OpenCode", "2.6.0")


@pytest.mark.asyncio
async def test_llm_log_sync_bad_row_is_skipped_and_recorded(split_env, caplog):
    async with split_env() as session:
        good_before = await _insert_spend_log(session, "good-1", 0)
        bad = await _insert_spend_log(session, "bad", 1, model="m" * 200)
        good_after = await _insert_spend_log(session, "good-2", 2)
        await session.commit()

    with caplog.at_level(logging.ERROR, logger=llm_log_tasks.__name__):
        await llm_log_tasks._sync()

    async with split_env() as session:
        synced = (
            await session.execute(
                text(
                    "SELECT request_id FROM aihelms.llm_call_logs "
                    "WHERE request_id LIKE :p"
                ),
                {"p": f"{TEST_PREFIX}%"},
            )
        ).scalars().all()
        orphan_contents = (
            await session.execute(
                text(
                    "SELECT count(*) FROM aihelms.llm_call_contents c "
                    "WHERE c.messages IS NOT NULL AND NOT EXISTS "
                    "(SELECT 1 FROM aihelms.llm_call_logs l WHERE l.id = c.id)"
                )
            )
        ).scalar_one()
        state = await session.get(SyncState, "llm_logs")
    skip = await _fetch_one(
        split_env,
        "SELECT reason FROM aihelms.llm_log_sync_skips WHERE request_id = :rid",
        bad,
    )
    assert sorted(synced) == sorted([good_before, good_after])
    assert skip is not None and "character varying(128)" in skip[0]
    assert bad in caplog.text
    assert orphan_contents == 0
    assert state.last_request_id == good_after, "跳过坏数据后游标必须继续前进"


@pytest.mark.asyncio
async def test_llm_log_sync_skips_when_previous_run_holds_lock(split_env, caplog):
    async with split_env() as session:
        request_id = await _insert_spend_log(session, "locked", 0)
        await session.commit()

    with caplog.at_level(logging.INFO, logger=llm_log_tasks.__name__):
        async with llm_log_tasks._sync_lock() as locked:
            assert locked
            await llm_log_tasks._sync()

    exists_sql = "SELECT 1 FROM aihelms.llm_call_logs WHERE request_id = :rid"
    assert "previous run still in progress" in caplog.text
    assert await _fetch_one(split_env, exists_sql, request_id) is None
    await llm_log_tasks._sync()
    assert await _fetch_one(split_env, exists_sql, request_id) is not None


@pytest.mark.asyncio
async def test_llm_log_sync_commits_each_100_rows_with_cursor(split_env, monkeypatch):
    async with split_env() as session:
        request_ids = [
            await _insert_spend_log(session, f"chunk-{index:03d}", index)
            for index in range(101)
        ]
        await session.commit()

    original_upsert = llm_log_tasks._upsert_spend_log_rows
    calls = 0

    async def fail_second_chunk(session, rows, cache=None):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated outage")
        return await original_upsert(session, rows, cache)

    monkeypatch.setattr(llm_log_tasks, "_upsert_spend_log_rows", fail_second_chunk)
    await llm_log_tasks._sync()

    async with split_env() as session:
        synced = (
            await session.execute(
                text(
                    "SELECT count(*) FROM aihelms.llm_call_logs "
                    "WHERE request_id LIKE :p"
                ),
                {"p": f"{TEST_PREFIX}chunk-%"},
            )
        ).scalar_one()
        state = await session.get(SyncState, "llm_logs")

    assert synced == 100, "第二组故障不得回滚已提交的第一组 100 条"
    assert state.last_request_id == request_ids[99], "游标必须停在已提交组末尾"


async def _insert_log(session, suffix: str, deployment_id: int | None) -> int:
    return (
        await session.execute(
            text(
                "INSERT INTO aihelms.llm_call_logs (request_id, model, started_at, "
                "deployment_id, prompt_tokens, completion_tokens, cache_read_tokens, "
                "cache_creation_tokens, internal_cost, external_cost) "
                "VALUES (:rid, 'pytest-model', :at, :dep, "
                "1000, 200, 300, 100, 9.9, 8.8) RETURNING id"
            ),
            {"rid": f"{TEST_PREFIX}{suffix}", "at": WINDOW_START, "dep": deployment_id},
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_llm_log_recalc_cost_uses_stored_tokens_and_keeps_orphan_cost(
    split_env, monkeypatch
):
    async with split_env() as session:
        deployment_id = (
            await session.execute(
                text(
                    "SELECT id FROM aihelms.model_deployments "
                    "WHERE billing_type = 'token' ORDER BY id LIMIT 1"
                )
            )
        ).scalar_one_or_none()
        if deployment_id is None:
            pytest.skip("库中没有按 token 计费的部署")
        priced_id = await _insert_log(session, "recalc-priced", deployment_id)
        orphan_id = await _insert_log(session, "recalc-orphan", None)
        floor_id = priced_id - 1 if orphan_id > priced_id else orphan_id - 1
        await session.commit()

    # 只重算本测试插入的两行
    original_select = llm_log_tasks.select

    def scoped_select(*entities):
        stmt = original_select(*entities)
        pattern = f"{TEST_PREFIX}recalc-%"
        return stmt.where(llm_log_tasks.LlmCallLog.request_id.like(pattern))

    monkeypatch.setattr(llm_log_tasks, "select", scoped_select)
    result = await llm_log_tasks._recalc_cost(batch_size=10)

    async with split_env() as session:
        rows = {
            row[0]: row[1:]
            for row in (
                await session.execute(
                    text(
                        "SELECT id, cache_read_tokens, cache_creation_tokens, "
                        "internal_cost, external_cost FROM aihelms.llm_call_logs "
                        "WHERE id > :floor AND request_id LIKE :p"
                    ),
                    {"floor": floor_id, "p": f"{TEST_PREFIX}recalc-%"},
                )
            ).all()
        }
        deployment = (
            await session.execute(
                text("SELECT model_info FROM aihelms.model_deployments WHERE id = :id"),
                {"id": deployment_id},
            )
        ).scalar_one()
    info = deployment or {}
    million = Decimal("1000000")

    def price(key: str) -> Decimal:
        return Decimal(str(info.get(key) or 0))

    expected_internal = (
        price("internal_input_cost") * 600 / million
        + price("internal_output_cost") * 200 / million
        + price("internal_cache_read_cost") * 300 / million
        + price("internal_cache_creation_cost") * 100 / million
    ).quantize(Decimal("0.000001"))
    assert result == {"processed": 2, "updated": 1}
    assert rows[priced_id][:2] == (300, 100), "cache token 不得被重算覆盖"
    assert rows[priced_id][2] == expected_internal
    kept = (300, 100, Decimal("9.900000"), Decimal("8.800000"))
    assert rows[orphan_id] == kept, "部署缺失时必须保留原成本"


@pytest.mark.asyncio
async def test_llm_log_detail_reads_ip_only_from_info_table(split_env):
    from services import llm_log_service

    async with split_env() as session:
        log_id = await _insert_log(session, "legacy-ip", None)
        await session.execute(
            text(
                "UPDATE aihelms.llm_call_logs SET requester_ip_address = :ip "
                "WHERE id = :id"
            ),
            {"id": log_id, "ip": "172.16.0.9"},
        )
        await session.execute(
            text(
                "INSERT INTO aihelms.llm_call_contents (id, messages, metadata) "
                "VALUES (:id, CAST(:messages AS jsonb), CAST(:meta AS jsonb))"
            ),
            {
                "id": log_id,
                "messages": json.dumps([{"role": "user", "content": "hello"}]),
                "meta": json.dumps({"requester_ip_address": "10.0.0.1"}),
            },
        )
        await session.commit()

    async with split_env() as session:
        detail = await llm_log_service.get_llm_log(
            session, log_id, content_visible=True
        )
        content = await llm_log_service.get_llm_log_content(
            session, log_id, content_visible=True
        )
        hidden = await llm_log_service.get_llm_log_content(
            session, log_id, content_visible=False
        )

    assert detail["requester_ip_address"] == "172.16.0.9"
    assert "messages" not in detail, "基本信息接口不得读取或返回正文"
    assert content["messages"] == [{"role": "user", "content": "hello"}]
    assert hidden == {
        "content_hidden": True,
        "messages": None,
        "response": None,
        "metadata": None,
    }
