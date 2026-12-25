"""客户端识别：按 aihelms.llm_client_rules 中的规则识别调用来源客户端及版本。

规则按 priority 升序逐条匹配，命中即返回；均未命中归为「其他」。
match_source 决定匹配对象：
- user_agent：LiteLLM request_tags 中的 User-Agent
- reported_client：客户端主动上报的 metadata.spend_logs_metadata.client
"""

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

OTHER_CLIENT = "其他"
MATCH_USER_AGENT = "user_agent"
MATCH_REPORTED_CLIENT = "reported_client"

_USER_AGENT_PREFIX = "user-agent:"
_VERSION_MAX_LENGTH = 64
_TEXT_MAX_LENGTH = 255
_WORKSPACE_KEYS = ("workspace", "workspace_name", "workspace_id")
_TASK_KEYS = ("task", "task_name", "task_id")


@dataclass(frozen=True)
class ClientRule:
    client: str
    match_source: str
    pattern: re.Pattern[str]
    version_pattern: re.Pattern[str] | None


@dataclass(frozen=True)
class ClientIdentity:
    client: str
    version: str | None


def compile_rules(
    rows: Iterable[tuple[str, str, str, str | None]],
) -> list[ClientRule]:
    """编译规则，rows 须已按优先级排序。正则写错的规则跳过并告警，不影响其余规则。"""
    rules: list[ClientRule] = []
    for client, match_source, pattern, version_pattern in rows:
        try:
            rules.append(
                ClientRule(
                    client=client,
                    match_source=match_source,
                    pattern=re.compile(pattern, re.IGNORECASE),
                    version_pattern=(
                        re.compile(version_pattern, re.IGNORECASE)
                        if version_pattern
                        else None
                    ),
                )
            )
        except re.error:
            logger.warning(
                "invalid llm client rule skipped: client=%s pattern=%s",
                client,
                pattern,
            )
    return rules


def extract_user_agents(request_tags: object) -> list[str]:
    """取 request_tags 中的 User-Agent 值，长串在前。

    LiteLLM 每次请求打两个标签（裸名称 + 完整串），版本号只在完整串里。
    """
    if not isinstance(request_tags, list):
        return []
    agents = [
        tag[len(_USER_AGENT_PREFIX):].strip()
        for tag in request_tags
        if isinstance(tag, str) and tag.lower().startswith(_USER_AGENT_PREFIX)
    ]
    return sorted((agent for agent in agents if agent), key=len, reverse=True)


def _reported_client(metadata: dict) -> str | None:
    reported = metadata.get("spend_logs_metadata")
    if not isinstance(reported, dict):
        return None
    value = reported.get("client")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _match_version(rule: ClientRule, candidates: list[str]) -> str | None:
    if rule.version_pattern is None:
        return None
    for candidate in candidates:
        found = rule.version_pattern.search(candidate)
        if found and found.groups() and found.group(1):
            return found.group(1)[:_VERSION_MAX_LENGTH]
    return None


def identify_client(
    rules: list[ClientRule], user_agents: list[str], metadata: dict
) -> ClientIdentity:
    reported = _reported_client(metadata)
    sources = {
        MATCH_USER_AGENT: user_agents,
        MATCH_REPORTED_CLIENT: [reported] if reported else [],
    }
    for rule in rules:
        candidates = sources.get(rule.match_source, [])
        if any(rule.pattern.search(candidate) for candidate in candidates):
            return ClientIdentity(rule.client, _match_version(rule, candidates))
    return ClientIdentity(OTHER_CLIENT, None)


def _pick_first(obj: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:_TEXT_MAX_LENGTH]
    return None


def extract_workspace_task(metadata: dict) -> tuple[str | None, str | None]:
    """从请求 metadata 中取工作区 / 任务。

    优先取嵌套的 ``spend_logs_metadata``，其次 ``metadata`` 子对象，最后顶层。
    超出列宽的部分截断，避免一条超长任务名导致整条日志无法入库。
    """
    candidates = [
        obj
        for obj in (
            metadata.get("spend_logs_metadata"),
            metadata.get("metadata"),
            metadata,
        )
        if isinstance(obj, dict)
    ]
    workspace: str | None = None
    task: str | None = None
    for obj in candidates:
        workspace = workspace or _pick_first(obj, _WORKSPACE_KEYS)
        task = task or _pick_first(obj, _TASK_KEYS)
    return workspace, task


def extract_requester_ip(metadata: dict) -> str | None:
    value = metadata.get("requester_ip_address")
    if isinstance(value, str) and value.strip():
        return value.strip()[:_VERSION_MAX_LENGTH]
    return None
