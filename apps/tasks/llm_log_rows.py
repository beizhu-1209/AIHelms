"""LiteLLM SpendLogs 行到平台调用日志的转换：关联反查、成本计算、客户端识别。

写库由 tasks.llm_log_tasks 负责，本模块不提交事务。
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.db import AiKey, LlmClientRule, Model, ModelDeployment, User
from services.model_service import ANTHROPIC_MODEL_SUFFIX
from utils.client_identification import (
    ClientRule,
    compile_rules,
    extract_requester_ip,
    extract_user_agents,
    extract_workspace_task,
    identify_client,
)

MILLION = Decimal("1000000")
COST_QUANTUM = Decimal("0.000001")
MASTER_KEY_TOKEN = "litellm_proxy_master_key"
DEFAULT_USER_ID = "default_user_id"

# SpendLogs 查询列顺序，_sync / _reconcile 的 SELECT 必须与此一致
COL_REQUEST_ID, COL_API_KEY, COL_USER, COL_MODEL, COL_PROVIDER, COL_CALL_TYPE = range(6)
COL_TOTAL_TOKENS, COL_PROMPT_TOKENS, COL_COMPLETION_TOKENS = 7, 8, 9
COL_START, COL_END, COL_COMPLETION_START = 10, 11, 12
COL_SESSION_ID, COL_STATUS = 13, 14
COL_METADATA, COL_MESSAGES, COL_RESPONSE, COL_PROXY_REQUEST = 15, 17, 18, 19
COL_REQUEST_TAGS, COL_MODEL_ID = 20, 21

DeploymentPair = tuple[ModelDeployment, Model]


@dataclass
class LookupCache:
    """单轮同步内的反查缓存与客户端规则。"""

    client_rules: list[ClientRule]
    ai_keys: dict[str, AiKey | None] = field(default_factory=dict)
    users: dict[str, User | None] = field(default_factory=dict)
    deployments: dict[str, DeploymentPair | None] = field(default_factory=dict)


@dataclass
class SpendLogRecord:
    request_id: str
    log_values: dict[str, object]
    content_values: dict[str, object]


async def load_lookup_cache(session: AsyncSession) -> LookupCache:
    result = await session.execute(
        select(
            LlmClientRule.client,
            LlmClientRule.match_source,
            LlmClientRule.pattern,
            LlmClientRule.version_pattern,
        )
        .where(LlmClientRule.is_active.is_(True))
        .order_by(LlmClientRule.priority, LlmClientRule.id)
    )
    return LookupCache(client_rules=compile_rules(result.all()))


def safe_int(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def parse_cache_tokens(metadata: dict) -> tuple[int, int]:
    usage_obj = metadata.get("usage_object") or {}
    if not isinstance(usage_obj, dict):
        return 0, 0

    details = usage_obj.get("prompt_tokens_details") or {}
    cache_read = 0
    if isinstance(details, dict):
        cache_read = safe_int(details.get("cached_tokens"))
    if cache_read == 0:
        cache_read = safe_int(usage_obj.get("cache_read_input_tokens"))
    cache_creation = safe_int(usage_obj.get("cache_creation_input_tokens"))
    return cache_read, cache_creation


def billable_prompt_tokens(
    prompt_tokens: int, cache_read: int, cache_creation: int
) -> int:
    return max(prompt_tokens - cache_read - cache_creation, 0)


def _price(info: dict, key: str) -> Decimal:
    return Decimal(str(info.get(key) or 0))


def _token_cost(
    info: dict,
    price_keys: tuple[str, str, str, str],
    tokens: tuple[int, int, int, int],
) -> Decimal:
    cost = sum(
        (_price(info, key) * count / MILLION for key, count in zip(price_keys, tokens)),
        Decimal("0"),
    )
    return cost.quantize(COST_QUANTUM)


_INTERNAL_PRICE_KEYS = (
    "internal_input_cost",
    "internal_output_cost",
    "internal_cache_read_cost",
    "internal_cache_creation_cost",
)
_EXTERNAL_PRICE_KEYS = (
    "input_cost",
    "output_cost",
    "cache_read_cost",
    "cache_creation_cost",
)


def calc_costs(
    deployment: ModelDeployment,
    prompt_tokens: int,
    completion_tokens: int,
    cache_read: int,
    cache_creation: int,
) -> tuple[Decimal, Decimal]:
    """按 deployment.model_info 定价（¥/百万 token）返回 (内部成本, 外部成本)。"""
    info = deployment.model_info or {}
    if (deployment.billing_type or "token") == "per_call":
        internal = info.get("internal_cost_per_call")
        external = info.get("cost_per_call") or deployment.cost_per_call
        return (
            Decimal(str(internal)) if internal else Decimal("0"),
            Decimal(str(external)) if external else Decimal("0"),
        )
    tokens = (
        billable_prompt_tokens(prompt_tokens, cache_read, cache_creation),
        completion_tokens,
        cache_read,
        cache_creation,
    )
    return (
        _token_cost(info, _INTERNAL_PRICE_KEYS, tokens),
        _token_cost(info, _EXTERNAL_PRICE_KEYS, tokens),
    )


def as_utc_datetime(value: datetime | None) -> datetime | None:
    if value and not value.tzinfo:
        return value.replace(tzinfo=timezone.utc)
    return value


def parse_json_object(raw: object) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _json_payload_or_none(raw: object) -> dict | list | None:
    return raw if isinstance(raw, (dict, list)) else None


def messages_from_payload(
    messages_raw: object, proxy_request_raw: object
) -> dict | list | None:
    if isinstance(messages_raw, (dict, list)) and messages_raw:
        return messages_raw
    proxy_request = parse_json_object(proxy_request_raw)
    proxy_messages = proxy_request.get("messages")
    if isinstance(proxy_messages, list) and proxy_messages:
        return proxy_messages
    # /v1/responses 的请求体用 input 承载对话内容，没有 messages
    proxy_input = proxy_request.get("input")
    if isinstance(proxy_input, list) and proxy_input:
        return proxy_input
    if isinstance(proxy_input, str) and proxy_input:
        return [{"role": "user", "content": proxy_input}]
    return None


async def _lookup_ai_key_id(
    session: AsyncSession, cache: LookupCache, api_key_token: str, metadata: dict
) -> int | None:
    if not api_key_token or api_key_token == MASTER_KEY_TOKEN:
        return None
    key_alias = metadata.get("user_api_key_alias") or ""
    cache_key = key_alias or api_key_token
    if cache_key not in cache.ai_keys:
        condition = (
            AiKey.litellm_key_alias == key_alias
            if key_alias
            else AiKey.litellm_key_id == api_key_token
        )
        result = await session.execute(select(AiKey).where(condition))
        cache.ai_keys[cache_key] = result.scalar_one_or_none()
    ai_key = cache.ai_keys[cache_key]
    return ai_key.id if ai_key else None


async def _lookup_user_id(
    session: AsyncSession, cache: LookupCache, user_field: str, metadata: dict
) -> int | None:
    key_user_id = metadata.get("user_api_key_user_id")
    user_lookup = (key_user_id if isinstance(key_user_id, str) else "") or user_field
    if not user_lookup or user_lookup == DEFAULT_USER_ID:
        return None
    if user_lookup not in cache.users:
        result = await session.execute(
            select(User).where(User.litellm_user_id == user_lookup)
        )
        cache.users[user_lookup] = result.scalar_one_or_none()
    user = cache.users[user_lookup]
    return user.id if user else None


async def _find_deployment_by_model(
    session: AsyncSession, model_name: str
) -> DeploymentPair | None:
    lookup_name = model_name
    if lookup_name.endswith(ANTHROPIC_MODEL_SUFFIX):
        lookup_name = lookup_name[: -len(ANTHROPIC_MODEL_SUFFIX)]
    candidates = [lookup_name]
    if "/" in lookup_name:
        candidates.append(lookup_name.split("/", 1)[1])
    for name in candidates:
        result = await session.execute(
            select(ModelDeployment, Model)
            .join(Model, Model.id == ModelDeployment.model_id)
            .where(Model.model_id == name)
            .limit(1)
        )
        pair = result.first()
        if pair:
            return pair
    return None


async def _lookup_deployment(
    session: AsyncSession, cache: LookupCache, litellm_model_id: str, model_name: str
) -> DeploymentPair | None:
    cache_key = litellm_model_id or model_name
    if not cache_key:
        return None
    if cache_key not in cache.deployments:
        pair = None
        if litellm_model_id:
            result = await session.execute(
                select(ModelDeployment, Model)
                .join(Model, Model.id == ModelDeployment.model_id)
                .where(ModelDeployment.litellm_model_id == litellm_model_id)
                .limit(1)
            )
            pair = result.first()
        if not pair and model_name:
            pair = await _find_deployment_by_model(session, model_name)
        cache.deployments[cache_key] = pair
    return cache.deployments[cache_key]


def _elapsed_ms(start: datetime | None, end: datetime | None) -> int | None:
    if not start or not end:
        return None
    return int((end - start).total_seconds() * 1000)


def _error_message(metadata: dict) -> str | None:
    error_info = metadata.get("error_information")
    if isinstance(error_info, dict):
        return error_info.get("error_message") or json.dumps(
            error_info, ensure_ascii=False
        )
    if isinstance(error_info, str):
        return error_info
    return None


def _token_and_time_values(row, metadata: dict) -> dict[str, object]:
    start = as_utc_datetime(row[COL_START])
    end = as_utc_datetime(row[COL_END])
    cache_read, cache_creation = parse_cache_tokens(metadata)
    return {
        "prompt_tokens": int(row[COL_PROMPT_TOKENS] or 0),
        "completion_tokens": int(row[COL_COMPLETION_TOKENS] or 0),
        "total_tokens": int(row[COL_TOTAL_TOKENS] or 0),
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_creation,
        "duration_ms": _elapsed_ms(start, end),
        "ttft_ms": _elapsed_ms(start, as_utc_datetime(row[COL_COMPLETION_START])),
        "started_at": start,
        "ended_at": end,
    }


def _client_values(cache: LookupCache, row, metadata: dict) -> dict[str, object]:
    identity = identify_client(
        cache.client_rules, extract_user_agents(row[COL_REQUEST_TAGS]), metadata
    )
    workspace, task = extract_workspace_task(metadata)
    return {
        "client": identity.client,
        "client_version": identity.version,
        "requester_ip_address": extract_requester_ip(metadata),
        "workspace": workspace,
        "task": task,
    }


async def build_record(
    session: AsyncSession, cache: LookupCache, row
) -> SpendLogRecord:
    """把一行 SpendLogs 转成调用信息与调用内容两部分的写入值。"""
    metadata = parse_json_object(row[COL_METADATA])
    model_name = row[COL_MODEL] or ""
    values = _token_and_time_values(row, metadata)
    litellm_model_id = (
        (str(row[COL_MODEL_ID]) if row[COL_MODEL_ID] else "")
        or metadata.get("model_id")
        or ""
    )
    deployment_pair = await _lookup_deployment(
        session, cache, litellm_model_id, model_name
    )
    internal_cost, external_cost = Decimal("0"), Decimal("0")
    if deployment_pair:
        internal_cost, external_cost = calc_costs(
            deployment_pair[0],
            values["prompt_tokens"],
            values["completion_tokens"],
            values["cache_read_tokens"],
            values["cache_creation_tokens"],
        )
    values.update(
        request_id=row[COL_REQUEST_ID],
        user_id=await _lookup_user_id(
            session, cache, row[COL_USER] or "", metadata
        ),
        ai_key_id=await _lookup_ai_key_id(
            session, cache, row[COL_API_KEY] or "", metadata
        ),
        deployment_id=deployment_pair[0].id if deployment_pair else None,
        model=model_name,
        provider=row[COL_PROVIDER] or "",
        call_type=row[COL_CALL_TYPE] or "",
        status=row[COL_STATUS] or "success",
        session_id=row[COL_SESSION_ID] or "",
        internal_cost=internal_cost,
        external_cost=external_cost,
        error_message=_error_message(metadata),
        **_client_values(cache, row, metadata),
    )
    content = {
        "messages": messages_from_payload(row[COL_MESSAGES], row[COL_PROXY_REQUEST]),
        "response": _json_payload_or_none(row[COL_RESPONSE]),
        "metadata_": metadata,
    }
    return SpendLogRecord(row[COL_REQUEST_ID], values, content)
