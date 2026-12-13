"""Per-user sliding-window RateLimitMiddleware to protect against spam and DoS floods."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject
from loguru import logger


class RateLimitMiddleware(BaseMiddleware):
    """Throttles excessive messages/callbacks per user using an in-memory sliding window."""

    def __init__(
        self,
        *,
        max_events: int = 12,
        window_seconds: float = 10.0,
        admin_ids: list[int] | None = None,
        max_tracked_users: int = 10_000,
    ) -> None:
        self.max_events = max_events
        self.window_seconds = window_seconds
        self.admin_ids = set(admin_ids or [])
        self.max_tracked_users = max_tracked_users
        self._hits: dict[int, deque[float]] = defaultdict(deque)
        self._last_warned: dict[int, float] = {}

    def _evict_if_oversized(self, now: float) -> None:
        if len(self._hits) <= self.max_tracked_users:
            return
        cutoff = now - self.window_seconds
        stale_ids = [uid for uid, q in self._hits.items() if not q or q[-1] < cutoff]
        for uid in stale_ids:
            self._hits.pop(uid, None)
            self._last_warned.pop(uid, None)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        tg_user = getattr(event, "from_user", None)
        if tg_user is None or tg_user.id in self.admin_ids:
            return await handler(event, data)

        now = time.monotonic()
        self._evict_if_oversized(now)

        user_id = tg_user.id
        timestamps = self._hits[user_id]
        cutoff = now - self.window_seconds
        while timestamps and timestamps[0] < cutoff:
            timestamps.popleft()

        if len(timestamps) >= self.max_events:
            logger.warning("Rate limit triggered for user_id={}", user_id)
            last_warn = self._last_warned.get(user_id, 0.0)
            if now - last_warn >= self.window_seconds:
                self._last_warned[user_id] = now
                if isinstance(event, CallbackQuery):
                    try:
                        await event.answer("Забагато запитів. Зачекайте кілька секунд.", show_alert=False)
                    except Exception:
                        pass
                elif isinstance(event, Message):
                    try:
                        await event.answer("⏳ Забагато запитів підряд. Зачекайте кілька секунд.")
                    except Exception:
                        pass
            return None

        timestamps.append(now)
        return await handler(event, data)
