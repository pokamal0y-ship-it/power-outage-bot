"""Unit tests for AccessControlMiddleware (admin/approved vs pending/revoked/rejected)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Message

from bot.middlewares.access_control import AccessControlMiddleware
from db.repository import DatabaseRepository
from models import UserStatus


def _make_fake_message(user_id: int, username: str | None = "tester", full_name: str = "Test User") -> Message:
    """Create a lightweight mock passing isinstance(..., Message) for middleware tests."""
    msg = AsyncMock(spec=Message)
    msg.from_user = SimpleNamespace(
        id=user_id,
        username=username,
        full_name=full_name,
        first_name=full_name.split()[0],
    )
    msg.answer = AsyncMock()
    return msg


@pytest.mark.asyncio
async def test_admin_user_auto_approved_and_passes(repo: DatabaseRepository) -> None:
    admin_id = 520066708
    notifications = SimpleNamespace(notify_admins=AsyncMock())
    middleware = AccessControlMiddleware(repo=repo, admin_ids=[admin_id], notifications=notifications)

    handler = AsyncMock(return_value="ok")
    event = _make_fake_message(admin_id, username="admin_user", full_name="Admin User")
    data: dict = {}

    result = await middleware(handler, event, data)

    assert result == "ok"
    handler.assert_awaited_once()
    notifications.notify_admins.assert_not_called()
    assert data["db_user"].is_admin is True
    assert data["db_user"].status == UserStatus.APPROVED


@pytest.mark.asyncio
async def test_approved_user_passes_middleware(repo: DatabaseRepository) -> None:
    await repo.ensure_user(user_id=1001, username="alice", full_name="Alice")
    await repo.set_user_status(1001, UserStatus.APPROVED)

    notifications = SimpleNamespace(notify_admins=AsyncMock())
    middleware = AccessControlMiddleware(repo=repo, admin_ids=[520066708], notifications=notifications)

    handler = AsyncMock(return_value="allowed")
    event = _make_fake_message(1001, username="alice", full_name="Alice")
    data: dict = {}

    result = await middleware(handler, event, data)

    assert result == "allowed"
    handler.assert_awaited_once()
    notifications.notify_admins.assert_not_called()


@pytest.mark.asyncio
async def test_pending_user_blocked_and_admin_notified_only_once(repo: DatabaseRepository) -> None:
    notifications = SimpleNamespace(notify_admins=AsyncMock())
    middleware = AccessControlMiddleware(repo=repo, admin_ids=[520066708], notifications=notifications)
    handler = AsyncMock(return_value="should_not_run")

    # First message from new user -> status pending + admin notified once
    first_msg = _make_fake_message(2002, username="newbie", full_name="New User")
    res1 = await middleware(handler, first_msg, {})

    assert res1 is None
    handler.assert_not_awaited()
    notifications.notify_admins.assert_awaited_once()
    first_msg.answer.assert_awaited_once()

    stored = await repo.get_user(2002)
    assert stored is not None
    assert stored.status == UserStatus.PENDING
    assert stored.admin_notified is True

    # Second message from same pending user -> still blocked, NO duplicate admin notification
    second_msg = _make_fake_message(2002, username="newbie", full_name="New User")
    res2 = await middleware(handler, second_msg, {})

    assert res2 is None
    handler.assert_not_awaited()
    assert notifications.notify_admins.await_count == 1
    second_msg.answer.assert_awaited_once()


@pytest.mark.asyncio
async def test_revoked_and_rejected_users_are_blocked(repo: DatabaseRepository) -> None:
    await repo.ensure_user(user_id=3003, username="revoked_u", full_name="Revoked")
    await repo.set_user_status(3003, UserStatus.REVOKED)

    await repo.ensure_user(user_id=3004, username="rejected_u", full_name="Rejected")
    await repo.set_user_status(3004, UserStatus.REJECTED)

    notifications = SimpleNamespace(notify_admins=AsyncMock())
    middleware = AccessControlMiddleware(repo=repo, admin_ids=[520066708], notifications=notifications)
    handler = AsyncMock(return_value="blocked")

    revoked_msg = _make_fake_message(3003, username="revoked_u", full_name="Revoked")
    rejected_msg = _make_fake_message(3004, username="rejected_u", full_name="Rejected")

    assert await middleware(handler, revoked_msg, {}) is None
    assert await middleware(handler, rejected_msg, {}) is None
    handler.assert_not_awaited()
    notifications.notify_admins.assert_not_called()
    assert "відкликано" in revoked_msg.answer.call_args.args[0].lower()
    assert "відхилено" in rejected_msg.answer.call_args.args[0].lower()


@pytest.mark.asyncio
async def test_admin_approve_button_executes_through_dispatcher_outer_middleware(
    repo: DatabaseRepository,
) -> None:
    """Regression test: outer_middleware must inject db_user BEFORE AdminOnlyFilter runs."""
    from datetime import datetime, timezone

    from aiogram import Bot, Dispatcher
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    from bot.handlers.admin import router as admin_router

    admin_id = 520066708
    pending_id = 999001
    await repo.ensure_admins([admin_id])
    await repo.ensure_user(user_id=pending_id, username="guest", full_name="Guest User")

    bot = AsyncMock(spec=Bot)
    bot.send_message = AsyncMock()
    bot.answer_callback_query = AsyncMock()
    bot.edit_message_text = AsyncMock()

    notifications = SimpleNamespace(notify_admins=AsyncMock())
    dp = Dispatcher(storage=MemoryStorage())
    mw = AccessControlMiddleware(repo=repo, admin_ids=[admin_id], notifications=notifications)
    dp.message.outer_middleware(mw)
    dp.callback_query.outer_middleware(mw)
    dp.include_router(admin_router)
    dp["repo"] = repo

    now = datetime.now(timezone.utc)
    update = Update(
        update_id=1,
        callback_query=CallbackQuery(
            id="cb-123",
            from_user=User(id=admin_id, is_bot=False, first_name="Admin"),
            chat_instance="inst-1",
            data=f"adm_approve:{pending_id}",
            message=Message(
                message_id=42,
                date=now,
                chat=Chat(id=admin_id, type="private"),
                text="Запит на доступ",
            ),
        ),
    )

    try:
        await dp.feed_update(bot, update)
    finally:
        admin_router._parent_router = None

    updated = await repo.get_user(pending_id)
    assert updated is not None
    assert updated.status == UserStatus.APPROVED
    # Approved user must receive welcome + onboarding messages
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_admin_force_check_button_handles_expired_callback_and_displays_result(
    repo: DatabaseRepository,
) -> None:
    """Force check button must complete and report summary even if callback.answer expires."""
    from datetime import datetime, timezone

    from aiogram import Bot, Dispatcher
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.methods import AnswerCallbackQuery, EditMessageText
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    from bot.handlers.admin import router as admin_router
    from services.scheduler import CheckSummary

    admin_id = 520066708
    await repo.ensure_admins([admin_id])

    executed_methods: list[object] = []

    async def fake_bot_call(method, request_timeout=None):
        executed_methods.append(method)
        if isinstance(method, AnswerCallbackQuery):
            raise TelegramBadRequest(method=method, message="Bad Request: query is too old")
        return True

    bot = AsyncMock(spec=Bot, side_effect=fake_bot_call)

    fake_monitor = SimpleNamespace(
        is_checking=False,
        check_schedules=AsyncMock(
            return_value=CheckSummary(
                success=True,
                source_name="poweron.loe.lviv.ua",
                dates_fetched=["2026-12-09"],
                notifications_sent=1,
                checked_at="16:35:00 09.12.2026",
                changes_detected=True,
            )
        ),
    )

    notifications = SimpleNamespace(notify_admins=AsyncMock())
    dp = Dispatcher(storage=MemoryStorage())
    mw = AccessControlMiddleware(repo=repo, admin_ids=[admin_id], notifications=notifications)
    dp.message.outer_middleware(mw)
    dp.callback_query.outer_middleware(mw)
    dp.include_router(admin_router)
    dp["repo"] = repo
    dp["monitor"] = fake_monitor

    now = datetime.now(timezone.utc)
    update = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb-expired",
            from_user=User(id=admin_id, is_bot=False, first_name="Admin"),
            chat_instance="inst-1",
            data="adm_force_check",
            message=Message(
                message_id=99,
                date=now,
                chat=Chat(id=admin_id, type="private"),
                text="Адмін-панель",
            ),
        ),
    )

    try:
        await dp.feed_update(bot, update)
    finally:
        admin_router._parent_router = None

    fake_monitor.check_schedules.assert_awaited_once()
    edit_calls = [m for m in executed_methods if isinstance(m, EditMessageText)]
    assert len(edit_calls) == 2
    assert "Виконується примусова перевірка" in edit_calls[0].text
    assert "Примусова перевірка завершена" in edit_calls[1].text


