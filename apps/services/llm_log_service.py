"""LLM 调用日志查询 Service：列表、基本信息、正文、筛选下拉。

列表、导出与详情基本信息只读调用信息表；正文接口按主键读内容表。
工作区、任务与正文同属内容范畴，受 LOG_DETAIL_CONTENT_VISIBLE_TO_ADMIN 管控，
无权查看时返回 ***。
"""

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from exceptions import NotFoundError
from repositories import llm_log_repo, usage_log_repo
from repositories.llm_log_repo import LlmLogFilter

__all__ = [
    "LlmLogFilter",
    "get_llm_log",
    "get_llm_log_content",
    "list_llm_logs",
    "llm_filters",
]

HIDDEN_CONTENT = "***"
_LOCAL_TZ = ZoneInfo(settings.timezone)
_COST_KEYS = (
    ("internal_input_cost", "internal_input_cost", "input"),
    ("internal_output_cost", "internal_output_cost", "output"),
    ("internal_cache_read_cost", "internal_cache_read_cost", "cache_read"),
    ("internal_cache_creation_cost", "internal_cache_creation_cost", "cache_creation"),
    ("external_input_cost", "input_cost", "input"),
    ("external_output_cost", "output_cost", "output"),
    ("external_cache_read_cost", "cache_read_cost", "cache_read"),
    ("external_cache_creation_cost", "cache_creation_cost", "cache_creation"),
)


async def list_llm_logs(
    session: AsyncSession, page: int, page_size: int, criteria: LlmLogFilter
) -> dict:
    total = await llm_log_repo.count_llm_logs(session, criteria)
    rows = await llm_log_repo.find_llm_logs(session, page, page_size, criteria)
    users = await usage_log_repo.load_users(session, [row["user_id"] for row in rows])
    keys = await usage_log_repo.load_ai_keys(
        session, [row["ai_key_id"] for row in rows]
    )
    deployments = await usage_log_repo.load_deployments(
        session, [row["deployment_id"] for row in rows]
    )
    return {
        "items": [
            _serialize_llm(row, users, keys, deployments.get(row["deployment_id"]))
            for row in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


async def get_llm_log(
    session: AsyncSession, log_id: int, content_visible: bool
) -> dict:
    log = await llm_log_repo.find_llm_log_by_id(session, log_id)
    if not log:
        raise NotFoundError("llm_log", log_id)
    users = await usage_log_repo.load_users(session, [log.user_id])
    keys = await usage_log_repo.load_ai_keys(session, [log.ai_key_id])
    deployments = await usage_log_repo.load_deployments(session, [log.deployment_id])
    deployment = deployments.get(log.deployment_id) if log.deployment_id else None
    item = _serialize_llm(_log_mapping(log), users, keys, deployment)
    item["deployment"] = deployment
    item["requester_ip_address"] = log.requester_ip_address
    item["content_hidden"] = not content_visible
    item["workspace"] = log.workspace if content_visible else HIDDEN_CONTENT
    item["task"] = log.task if content_visible else HIDDEN_CONTENT
    return item


async def get_llm_log_content(
    session: AsyncSession, log_id: int, content_visible: bool
) -> dict:
    log = await llm_log_repo.find_llm_log_by_id(session, log_id)
    if not log:
        raise NotFoundError("llm_log", log_id)
    if not content_visible:
        return {
            "content_hidden": True,
            "messages": None,
            "response": None,
            "metadata": None,
        }
    content = await llm_log_repo.find_llm_content_by_id(session, log_id)
    return {
        "content_hidden": False,
        "messages": content.messages if content else None,
        "response": content.response if content else None,
        "metadata": content.metadata_ if content else None,
    }


async def llm_filters(session: AsyncSession, content_visible: bool = False) -> dict:
    raw = await llm_log_repo.llm_log_filters(session)
    users = await usage_log_repo.load_users(session, raw["user_ids"])
    keys = await usage_log_repo.load_ai_keys(session, raw["ai_key_ids"])
    return {
        "users": [users[u] for u in raw["user_ids"] if u in users],
        "ai_keys": [keys[k] for k in raw["ai_key_ids"] if k in keys],
        "models": raw["models"],
        "providers": raw["providers"],
        "clients": raw["clients"],
        "user_key_pairs": [
            {"user_id": user_id, "ai_key_id": ai_key_id}
            for user_id, ai_key_id in raw["user_key_pairs"]
        ],
        "content_visible": content_visible,
    }


def _log_mapping(log: object) -> dict[str, object]:
    return {
        column: getattr(log, column)
        for column in llm_log_repo.LLM_LIST_COLUMN_NAMES
    }


def _fmt_time(dt: datetime | None) -> str | None:
    if not dt:
        return None
    return dt.astimezone(_LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _decimal(value: object) -> Decimal:
    return Decimal(str(value or 0))


def _format_cost(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.000001")))


def _llm_cost_breakdown(log: object, deployment: dict | None) -> dict[str, str]:
    """按部署定价拆分成本细项。log 可为 ORM 对象或列表查询的行映射。"""
    zero = _format_cost(Decimal("0"))
    empty = {key: zero for key, _, _ in _COST_KEYS}
    if not deployment or deployment.get("billing_type") != "token":
        return empty
    model_info = deployment.get("model_info") or {}
    if not isinstance(model_info, dict):
        return empty

    def field(name: str) -> int:
        value = log.get(name) if isinstance(log, Mapping) else getattr(log, name)
        return int(value or 0)

    cache_read = field("cache_read_tokens")
    cache_creation = field("cache_creation_tokens")
    tokens = {
        "input": max(field("prompt_tokens") - cache_read - cache_creation, 0),
        "output": field("completion_tokens"),
        "cache_read": cache_read,
        "cache_creation": cache_creation,
    }
    million = Decimal("1000000")
    return {
        key: _format_cost(
            _decimal(model_info.get(price_key)) * tokens[token_kind] / million
        )
        for key, price_key, token_kind in _COST_KEYS
    }


def _serialize_llm(
    row: Mapping[str, object], users: dict, keys: dict, deployment: dict | None
) -> dict:
    user_id, key_id = row["user_id"], row["ai_key_id"]
    return {
        "id": row["id"],
        "request_id": row["request_id"],
        "user": users.get(user_id) if user_id else None,
        "ai_key": keys.get(key_id) if key_id else None,
        "model": row["model"],
        "provider": row["provider"],
        "call_type": row["call_type"],
        "status": row["status"],
        "prompt_tokens": row["prompt_tokens"],
        "completion_tokens": row["completion_tokens"],
        "total_tokens": row["total_tokens"],
        "cache_read_tokens": row["cache_read_tokens"],
        "cache_creation_tokens": row["cache_creation_tokens"],
        **_llm_cost_breakdown(row, deployment),
        "external_cost": str(row["external_cost"]),
        "internal_cost": str(row["internal_cost"]),
        "duration_ms": row["duration_ms"],
        "ttft_ms": row["ttft_ms"],
        "started_at": _fmt_time(row["started_at"]),
        "ended_at": _fmt_time(row["ended_at"]),
        "session_id": row["session_id"],
        "client": row["client"],
        "client_version": row["client_version"],
        "error_message": row["error_message"],
    }
