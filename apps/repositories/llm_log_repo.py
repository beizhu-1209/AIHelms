"""LLM 调用日志查询 Repository。

列表、计数、筛选只查调用信息表 llm_call_logs；正文只在详情按主键查 llm_call_contents。
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import RowMapping, distinct, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.db import Credential, LlmCallContent, LlmCallLog, Model, ModelDeployment

_ANTHROPIC_MODEL_SUFFIX = "(Anthropic)"


def _llm_model_lookup_names(model_name: str) -> set[str]:
    names = {model_name}
    if model_name.endswith(_ANTHROPIC_MODEL_SUFFIX):
        names.add(model_name[: -len(_ANTHROPIC_MODEL_SUFFIX)])
    for name in list(names):
        if "/" in name:
            names.add(name.split("/", 1)[1])
    return {name for name in names if name}


def _normalized_llm_model_names(model_names: set[str]) -> set[str]:
    names: set[str] = set()
    for model_name in model_names:
        lookup_names = _llm_model_lookup_names(str(model_name).strip())
        names.update(name.lower() for name in lookup_names)
    return names


def _is_current_llm_model(model_name: str, current_model_names: set[str]) -> bool:
    return bool(
        _normalized_llm_model_names({model_name})
        & _normalized_llm_model_names(current_model_names)
    )


def _routable_deployment_condition():
    return (
        Model.is_active.is_(True),
        ModelDeployment.is_active.is_(True),
        or_(
            ModelDeployment.credential_id.is_(None),
            Credential.is_active.is_(True),
        ),
    )


def _current_llm_model_names(
    model_rows: list[tuple[str | None, str | None, dict | None]],
) -> set[str]:
    names: set[str] = set()
    for model_id, model_name, litellm_params in model_rows:
        if model_id:
            names.add(model_id)
        if model_name:
            names.add(model_name)
        if isinstance(litellm_params, dict):
            litellm_model = litellm_params.get("model")
            if litellm_model:
                names.add(str(litellm_model))
    return names


def _is_active_llm_model_option(
    model_name: str, id_active_model_names: set[str], current_model_names: set[str]
) -> bool:
    if model_name in id_active_model_names:
        return True
    return _is_current_llm_model(model_name, current_model_names)


@dataclass(frozen=True)
class LlmLogFilter:
    start_time: datetime | None = None
    end_time: datetime | None = None
    user_id: int | None = None
    ai_key_id: int | None = None
    model: str | None = None
    models: list[str] | None = None
    provider: str | None = None
    status: str | None = None
    client: str | None = None


# 列表/导出只取展示列；workspace、task 属内容范畴只在详情返回
_LLM_LIST_COLUMNS = (
    LlmCallLog.id,
    LlmCallLog.request_id,
    LlmCallLog.user_id,
    LlmCallLog.ai_key_id,
    LlmCallLog.deployment_id,
    LlmCallLog.model,
    LlmCallLog.provider,
    LlmCallLog.call_type,
    LlmCallLog.status,
    LlmCallLog.prompt_tokens,
    LlmCallLog.completion_tokens,
    LlmCallLog.total_tokens,
    LlmCallLog.cache_read_tokens,
    LlmCallLog.cache_creation_tokens,
    LlmCallLog.external_cost,
    LlmCallLog.internal_cost,
    LlmCallLog.duration_ms,
    LlmCallLog.ttft_ms,
    LlmCallLog.started_at,
    LlmCallLog.ended_at,
    LlmCallLog.session_id,
    LlmCallLog.client,
    LlmCallLog.client_version,
    LlmCallLog.error_message,
)
LLM_LIST_COLUMN_NAMES = tuple(column.key for column in _LLM_LIST_COLUMNS)


def _apply_llm_filters(stmt, criteria: LlmLogFilter):
    if criteria.start_time is not None:
        stmt = stmt.where(LlmCallLog.started_at >= criteria.start_time)
    if criteria.end_time is not None:
        stmt = stmt.where(LlmCallLog.started_at <= criteria.end_time)
    if criteria.user_id is not None:
        stmt = stmt.where(LlmCallLog.user_id == criteria.user_id)
    if criteria.ai_key_id is not None:
        stmt = stmt.where(LlmCallLog.ai_key_id == criteria.ai_key_id)
    if criteria.models:
        stmt = stmt.where(LlmCallLog.model.in_(criteria.models))
    elif criteria.model:
        stmt = stmt.where(LlmCallLog.model == criteria.model)
    if criteria.provider:
        stmt = stmt.where(LlmCallLog.provider == criteria.provider)
    if criteria.client:
        stmt = stmt.where(LlmCallLog.client == criteria.client)
    if criteria.status == "success":
        stmt = stmt.where(LlmCallLog.status == "success")
    elif criteria.status == "failure":
        stmt = stmt.where(LlmCallLog.status != "success")
    return stmt


async def find_llm_logs(
    session: AsyncSession, page: int, page_size: int, criteria: LlmLogFilter
) -> list[RowMapping]:
    stmt = select(*_LLM_LIST_COLUMNS).order_by(LlmCallLog.started_at.desc())
    stmt = _apply_llm_filters(stmt, criteria)
    stmt = stmt.limit(page_size).offset((page - 1) * page_size)
    result = await session.execute(stmt)
    return list(result.mappings().all())


async def count_llm_logs(session: AsyncSession, criteria: LlmLogFilter) -> int:
    stmt = _apply_llm_filters(select(func.count(LlmCallLog.id)), criteria)
    result = await session.execute(stmt)
    return result.scalar_one()


async def find_llm_log_by_id(session: AsyncSession, log_id: int) -> LlmCallLog | None:
    result = await session.execute(select(LlmCallLog).where(LlmCallLog.id == log_id))
    return result.scalar_one_or_none()


async def find_llm_content_by_id(
    session: AsyncSession, log_id: int
) -> LlmCallContent | None:
    result = await session.execute(
        select(LlmCallContent).where(LlmCallContent.id == log_id)
    )
    return result.scalar_one_or_none()


async def llm_log_filters(session: AsyncSession) -> dict:
    actors = (await session.execute(
        select(distinct(LlmCallLog.user_id)).where(LlmCallLog.user_id.isnot(None))
    )).scalars().all()
    keys = (await session.execute(
        select(distinct(LlmCallLog.ai_key_id)).where(LlmCallLog.ai_key_id.isnot(None))
    )).scalars().all()
    models = (await session.execute(
        select(distinct(LlmCallLog.model)).order_by(LlmCallLog.model)
    )).scalars().all()
    providers = (await session.execute(
        select(distinct(LlmCallLog.provider))
        .where(LlmCallLog.provider.isnot(None))
        .order_by(LlmCallLog.provider)
    )).scalars().all()
    clients = (await session.execute(
        select(distinct(LlmCallLog.client))
        .where(LlmCallLog.client.isnot(None))
        .order_by(LlmCallLog.client)
    )).scalars().all()
    user_key_pairs = (
        await session.execute(
            select(LlmCallLog.user_id, LlmCallLog.ai_key_id)
            .where(
                LlmCallLog.user_id.isnot(None),
                LlmCallLog.ai_key_id.isnot(None),
            )
            .distinct()
        )
    ).all()
    routable_conditions = _routable_deployment_condition()
    id_active_model_names = set((await session.execute(
        select(distinct(LlmCallLog.model))
        .join(ModelDeployment, LlmCallLog.deployment_id == ModelDeployment.id)
        .join(Model, Model.id == ModelDeployment.model_id)
        .outerjoin(Credential, Credential.id == ModelDeployment.credential_id)
        .where(*routable_conditions)
    )).scalars().all())
    current_model_rows = (await session.execute(
        select(Model.model_id, Model.name, ModelDeployment.litellm_params)
        .join(ModelDeployment, ModelDeployment.model_id == Model.id)
        .outerjoin(Credential, Credential.id == ModelDeployment.credential_id)
        .where(*routable_conditions)
    )).all()
    current_model_names = _current_llm_model_names(current_model_rows)
    return {
        "user_ids": [u for u in actors if u],
        "ai_key_ids": [k for k in keys if k],
        "models": [
            {
                "value": m,
                "active": _is_active_llm_model_option(
                    m, id_active_model_names, current_model_names
                ),
            }
            for m in models
            if m
        ],
        "providers": [p for p in providers if p],
        "clients": [c for c in clients if c],
        "user_key_pairs": [
            (int(user_id), int(ai_key_id))
            for user_id, ai_key_id in user_key_pairs
        ],
    }
