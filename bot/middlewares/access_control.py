"""Whitelist AccessControlMiddleware for aiogram 3.x."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject
from loguru import logger

from bot.keyboards.admin import access_request_keyboard
from bot.texts import format_admin_user_card
from db.repository import DatabaseRepository
from models import UserStatus
from services.notifications import NotificationService


class AccessControlMiddleware(BaseMiddleware):
    """Enforces manual whitelist approval before allowing any bot interaction."""

    def __init__(
        self,
        repo: DatabaseRepository,
        admin_ids: list[int],
        notifications: NotificationService,
        *,
        max_admin_alerts_per_minute: int = 10,
    ) -> None:
        self.repo = repo
        self.admin_ids = set(admin_ids)
        self.notifications = notifications
        self.max_admin_alerts_per_minute = max_admin_alerts_per_minute
        self._admin_alert_times: deque[float] = deque()

    def _can_send_admin_alert(self) -> bool:
        now = time.monotonic()
        cutoff = now - 60.0
        while self._admin_alert_times and self._admin_alert_times[0] < cutoff:
            self._admin_alert_times.popleft()
        if len(self._admin_alert_times) >= self.max_admin_alerts_per_minute:
            return False
        self._admin_alert_times.append(now)
        return True

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user = getattr(event, "from_user", None)
        if tg_user is None:
            return await handler(event, data)

        is_admin = tg_user.id in self.admin_ids
        full_name = tg_user.full_name or tg_user.first_name or ""
        db_user, created = await self.repo.ensure_user(
            user_id=tg_user.id,
            username=tg_user.username,
            full_name=full_name,
            is_admin=is_admin,
        )
        data["db_user"] = db_user

        if db_user.status == UserStatus.APPROVED:
            return await handler(event, data)

        if db_user.status == UserStatus.PENDING:
            if not db_user.admin_notified:
                if self._can_send_admin_alert():
                    logger.info(
                        "New unauthorized user {} (@{}); notifying admins for approval",
                        db_user.user_id,
                        db_user.username,
                    )
                    await self.notifications.notify_admins(
                        format_admin_user_card(db_user),
                        reply_markup=access_request_keyboard(db_user.user_id),
                    )
                    await self.repo.mark_admin_notified(db_user.user_id)
                else:
                    logger.warning(
                        "Admin alert flood cap reached; suppressed immediate card for user {}",
                        db_user.user_id,
                    )

            waiting_text = (
                "⏳ <b>Ваш запит на доступ надіслано адміністратору.</b>\n\n"
                "Щойно адміністратор схвалить заявку, бот автоматично надішле вам сповіщення."
                if created or not db_user.admin_notified
                else "⏳ Ваш запит усе ще на розгляді в адміністратора. Будь ласка, зачекайте на підтвердження."
            )
            await self._reply_blocked(event, waiting_text)
            return None

        if db_user.status == UserStatus.REJECTED:
            await self._reply_blocked(
                event,
                "❌ На жаль, ваш запит на доступ до бота було відхилено адміністратором.",
            )
            return None

        # UserStatus.REVOKED
        await self._reply_blocked(
            event,
            "🚫 Ваш доступ до бота відкликано адміністратором. Зверніться до нього для відновлення.",
        )
        return None

    @staticmethod
    async def _reply_blocked(event: TelegramObject, text: str) -> None:
        if isinstance(event, Message):
            await event.answer(text, parse_mode="HTML")
        elif isinstance(event, CallbackQuery):
            await event.answer("Доступ обмежено.", show_alert=True)
            if event.message is not None:
                await event.message.answer(text, parse_mode="HTML")
