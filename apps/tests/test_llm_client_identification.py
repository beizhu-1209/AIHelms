"""客户端识别规则测试：内置规则（migrations/020）对真实 User-Agent 样本的识别结果。"""

import re
from pathlib import Path

import pytest

from utils.client_identification import (
    OTHER_CLIENT,
    compile_rules,
    extract_requester_ip,
    extract_user_agents,
    extract_workspace_task,
    identify_client,
)

_DB_DIR = Path(__file__).resolve().parents[2] / "docker/db"
MIGRATION = _DB_DIR / "migrations/020_create_llm_client_rules.sql"
INIT_SQL = _DB_DIR / "init.sql"
_ROW = re.compile(
    r"\('([^']+)', (?:'(cli|desktop)'|NULL), '([^']+)', "
    r"'((?:[^']|'')*)', '((?:[^']|'')*)', (\d+)\)"
)


def _builtin_rows(sql: str) -> list[tuple[str, str, str, str, int, str]]:
    block = sql[sql.index("INSERT INTO aihelms.llm_client_rules"):]
    block = block[: block.index("ON CONFLICT")]
    return [
        (client, source, pattern, version, int(priority), client_type)
        for client, client_type, source, pattern, version, priority in _ROW.findall(
            block
        )
    ]


@pytest.fixture(scope="module")
def rules():
    rows = sorted(
        _builtin_rows(MIGRATION.read_text(encoding="utf-8")), key=lambda r: r[4]
    )
    return compile_rules([row[:4] for row in rows])


def _identify(rules, tags: list[str], metadata: dict | None = None):
    return identify_client(rules, extract_user_agents(tags), metadata or {})


def test_client_rules_init_sql_matches_migration() -> None:
    assert _builtin_rows(INIT_SQL.read_text(encoding="utf-8")) == _builtin_rows(
        MIGRATION.read_text(encoding="utf-8")
    )


def test_client_rules_form_is_null_when_not_explicit() -> None:
    rows = _builtin_rows(MIGRATION.read_text(encoding="utf-8"))
    explicit = {
        "AIHelms Desktop": "desktop",
        "Codex Desktop": "desktop",
        "Codex CLI": "cli",
        "Claude Desktop": "desktop",
        "Claude CLI": "cli",
    }

    assert len(rows) == 10, "内置规则行未被完整解析"
    for client, *_, client_type in rows:
        assert (client_type or None) == explicit.get(client), client


@pytest.mark.parametrize(
    ("tags", "client", "version"),
    [
        (
            ["User-Agent: opencode", "User-Agent: opencode/latest/2.6.0/desktop"],
            "OpenCode",
            "2.6.0",
        ),
        (
            [
                "User-Agent: deepseek-harness",
                "User-Agent: deepseek-harness/0.2.0-rc.2 "
                "(+https://github.com/deepseek-ai/deepseek-harness)",
            ],
            "DeepSeek Harness",
            "0.2.0-rc.2",
        ),
        (
            [
                "User-Agent: Codex Desktop",
                "User-Agent: Codex Desktop/0.179.0-alpha.5.1 "
                "(Windows 10.0.26300; x86_64) unknown (Codex Desktop; 26.1215.41732)",
            ],
            "Codex Desktop",
            "0.179.0-alpha.5.1",
        ),
        (
            ["User-Agent: codex_cli_rs/0.40.0 (Mac OS 15.6.1; arm64)"],
            "Codex CLI",
            "0.40.0",
        ),
        (
            [
                "User-Agent: WorkBuddy",
                "User-Agent: WorkBuddy/5.13.2 WorkBuddy/5.13.2 CLI/2.185.0",
            ],
            "WorkBuddy",
            "5.13.2",
        ),
        (["User-Agent: claude-cli/2.0.14 (external, cli)"], "Claude CLI", "2.0.14"),
        (["User-Agent: Claude Desktop/1.2.3"], "Claude Desktop", "1.2.3"),
        (["User-Agent: zcode"], "Zcode", None),
        (["User-Agent: pi/0.9.1"], "PI", "0.9.1"),
    ],
)
def test_client_rules_identify_known_user_agents(rules, tags, client, version) -> None:
    identity = _identify(rules, tags)

    assert (identity.client, identity.version) == (client, version)


@pytest.mark.parametrize(
    "tags",
    [
        ["User-Agent: Java-http-client", "User-Agent: Java-http-client/17.0.21.1"],
        ["User-Agent: Python-urllib", "User-Agent: Python-urllib/3.12"],
        ["User-Agent: AsyncOpenAI", "User-Agent: AsyncOpenAI/Python 3.57.0"],
        [],
    ],
)
def test_client_rules_sdk_user_agents_fall_back_to_other(rules, tags) -> None:
    identity = _identify(rules, tags)

    assert (identity.client, identity.version) == (OTHER_CLIENT, None)


def test_client_rules_reported_desktop_client_wins_over_user_agent(rules) -> None:
    metadata = {
        "spend_logs_metadata": {
            "client": "AI Helms Desktop 1.0.5",
            "workspace": "测试工作区",
            "task": "你好啊",
        }
    }

    identity = _identify(rules, ["User-Agent: deepseek-harness/0.2.1-rc.3"], metadata)

    assert (identity.client, identity.version) == ("AIHelms Desktop", "1.0.5")
    assert extract_workspace_task(metadata) == ("测试工作区", "你好啊")


def test_client_rules_invalid_pattern_is_skipped() -> None:
    compiled = compile_rules(
        [
            ("Broken", "user_agent", "(", None),
            ("OpenCode", "user_agent", "opencode", None),
        ]
    )

    assert [rule.client for rule in compiled] == ["OpenCode"]


def test_client_metadata_fields_are_truncated_to_column_width() -> None:
    metadata = {"task": "长" * 400, "requester_ip_address": " 10.0.0.1 "}

    _, task = extract_workspace_task(metadata)

    assert len(task) == 255
    assert extract_requester_ip(metadata) == "10.0.0.1"
    assert extract_requester_ip({}) is None
