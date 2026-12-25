"""Web / admin 登录支持用户名或邮箱的测试。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.security import get_password_hash
from exceptions import ForbiddenError, UnauthorizedError
from models.db import User
from services import auth_service, user_service

PASSWORD = "correct-horse"


def _user(username: str, email: str, is_active: bool = True) -> User:
    return User(
        id=1,
        username=username,
        email=email,
        hashed_password=get_password_hash(PASSWORD),
        is_active=is_active,
        is_admin=False,
    )


def _patch_finder(user: User | None) -> object:
    return patch.object(
        auth_service.user_repo,
        "find_user_by_account",
        AsyncMock(return_value=user),
    )


@pytest.mark.asyncio
async def test_authenticate_with_username_returns_user():
    user = _user("alice", "alice@example.com")
    with _patch_finder(user) as finder:
        result = await auth_service.authenticate(AsyncMock(), "alice", PASSWORD)
    assert result is user
    assert finder.await_args.args[1] == "alice"


@pytest.mark.asyncio
async def test_authenticate_with_email_returns_user():
    user = _user("alice", "alice@example.com")
    with _patch_finder(user) as finder:
        result = await auth_service.authenticate(
            AsyncMock(), "alice@example.com", PASSWORD
        )
    assert result is user
    assert finder.await_args.args[1] == "alice@example.com"


@pytest.mark.asyncio
async def test_authenticate_unknown_account_raises_unauthorized():
    with _patch_finder(None):
        with pytest.raises(UnauthorizedError, match="账号或密码错误"):
            await auth_service.authenticate(AsyncMock(), "nobody@example.com", PASSWORD)


@pytest.mark.asyncio
async def test_authenticate_wrong_password_raises_unauthorized():
    with _patch_finder(_user("alice", "alice@example.com")):
        with pytest.raises(UnauthorizedError, match="账号或密码错误"):
            await auth_service.authenticate(AsyncMock(), "alice@example.com", "wrong")


@pytest.mark.asyncio
async def test_authenticate_inactive_user_raises_unauthorized():
    with _patch_finder(_user("alice", "alice@example.com", is_active=False)):
        with pytest.raises(UnauthorizedError, match="账户已被禁用"):
            await auth_service.authenticate(AsyncMock(), "alice@example.com", PASSWORD)


@pytest.mark.asyncio
async def test_ensure_super_admin_existing_user_syncs_env_password():
    user = _user("admin", "admin@aihelms.local")
    user.is_super_admin = True
    result = MagicMock()
    result.scalar_one_or_none.return_value = user
    session = AsyncMock()
    session.execute.return_value = result
    session_context = MagicMock()
    session_context.__aenter__ = AsyncMock(return_value=session)
    session_context.__aexit__ = AsyncMock(return_value=False)

    with patch.object(auth_service, "async_session", return_value=session_context):
        await auth_service.ensure_super_admin("env-password")

    assert auth_service.verify_password("env-password", user.hashed_password)
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_change_password_super_admin_raises_forbidden():
    user = _user("admin", "admin@aihelms.local")
    user.is_super_admin = True
    result = MagicMock()
    result.scalar_one_or_none.return_value = user
    session = AsyncMock()
    session.execute.return_value = result

    with pytest.raises(ForbiddenError, match="只能通过环境变量修改"):
        await auth_service.change_password(session, user.id, PASSWORD, "new-password")

    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_super_admin_raises_forbidden(monkeypatch):
    user = _user("admin", "admin@aihelms.local")
    user.is_super_admin = True
    monkeypatch.setattr(
        user_service.user_repo,
        "find_user_by_id",
        AsyncMock(return_value=user),
    )
    session = AsyncMock()

    with pytest.raises(ForbiddenError, match="只能通过环境变量修改"):
        await user_service.reset_password(session, user.id, "new-password")

    session.commit.assert_not_awaited()
