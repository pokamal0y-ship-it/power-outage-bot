"""Automatic Primary -> Telegram Fallback manager with recovery detection and admin alerts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from loguru import logger

from db.repository import DatabaseRepository
from models import ScheduleFetchResult
from providers.base import ProviderError, ScheduleProvider

AlertCallback = Callable[[str], Awaitable[None]]


@dataclass(slots=True)
class ProviderHealthStatus:
    """Snapshot of active provider, error counts, and last check timestamp."""

    active_mode: str  # "website" | "telegram"
    active_source_name: str
    last_check_at: str | None
    consecutive_primary_errors: int
    total_primary_errors: int
    last_error: str | None


class FallbackScheduleManager:
    """Coordinates Primary WebsiteProvider with automatic fallback to TelegramChannelProvider."""

    def __init__(
        self,
        primary: ScheduleProvider,
        fallback: ScheduleProvider,
        repo: DatabaseRepository,
        *,
        on_fallback_activated: AlertCallback | None = None,
        on_primary_recovered: AlertCallback | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.repo = repo
        self.on_fallback_activated = on_fallback_activated
        self.on_primary_recovered = on_primary_recovered

        self._active_mode: str = "website"
        self._active_source_name: str = primary.name
        self._last_check_at: str | None = None
        self._consecutive_primary_errors: int = 0
        self._total_primary_errors: int = 0
        self._last_error: str | None = None

    async def restore_state(self) -> None:
        """Load persisted provider health metrics from SQLite on bot startup."""
        self._active_mode = (await self.repo.get_state("active_mode", "website")) or "website"
        self._active_source_name = (
            await self.repo.get_state("active_source_name", self.primary.name)
        ) or self.primary.name
        self._last_check_at = await self.repo.get_state("last_check_at")
        self._consecutive_primary_errors = int(
            (await self.repo.get_state("consecutive_primary_errors", "0")) or "0"
        )
        self._total_primary_errors = int(
            (await self.repo.get_state("total_primary_errors", "0")) or "0"
        )
        self._last_error = await self.repo.get_state("last_error")

    async def _persist_state(self) -> None:
        await self.repo.set_state("active_mode", self._active_mode)
        await self.repo.set_state("active_source_name", self._active_source_name)
        if self._last_check_at:
            await self.repo.set_state("last_check_at", self._last_check_at)
        await self.repo.set_state(
            "consecutive_primary_errors", str(self._consecutive_primary_errors)
        )
        await self.repo.set_state("total_primary_errors", str(self._total_primary_errors))
        await self.repo.set_state("last_error", self._last_error or "")

    def get_health_status(self) -> ProviderHealthStatus:
        """Return current provider state for the admin dashboard."""
        return ProviderHealthStatus(
            active_mode=self._active_mode,
            active_source_name=self._active_source_name,
            last_check_at=self._last_check_at,
            consecutive_primary_errors=self._consecutive_primary_errors,
            total_primary_errors=self._total_primary_errors,
            last_error=self._last_error or None,
        )

    async def fetch_schedules(self, reference_now: datetime) -> ScheduleFetchResult:
        """Try Primary website provider; switch seamlessly to Telegram fallback on failure."""
        self._last_check_at = reference_now.isoformat()
        was_in_fallback = self._active_mode == "telegram"

        try:
            result = await self.primary.fetch_schedules(reference_now)
            self._active_mode = "website"
            self._active_source_name = result.source_name
            self._consecutive_primary_errors = 0
            self._last_error = None
            await self._persist_state()

            if was_in_fallback:
                logger.info("Primary provider {} recovered; switching back from fallback", self.primary.name)
                if self.on_primary_recovered is not None:
                    await self.on_primary_recovered(
                        f"Основне джерело ({result.source_name}) знову доступне. "
                        "Бот повернувся до роботи з офіційним сайтом."
                    )
            return result

        except ProviderError as primary_exc:
            self._consecutive_primary_errors += 1
            self._total_primary_errors += 1
            self._last_error = str(primary_exc)
            logger.warning(
                "Primary provider {} failed (consecutive={}): {}. Activating fallback.",
                self.primary.name,
                self._consecutive_primary_errors,
                primary_exc,
            )

            try:
                fallback_result = await self.fallback.fetch_schedules(reference_now)
                self._active_mode = "telegram"
                self._active_source_name = fallback_result.source_name
                await self._persist_state()

                if not was_in_fallback and self.on_fallback_activated is not None:
                    await self.on_fallback_activated(
                        f"Основний сайт недоступний ({primary_exc}).\n"
                        f"Бот автоматично перейшов на резервне джерело: {fallback_result.source_name}."
                    )
                return fallback_result
            except ProviderError as fallback_exc:
                self._active_mode = "telegram"
                self._last_error = f"Primary: {primary_exc} | Fallback: {fallback_exc}"
                await self._persist_state()
                raise ProviderError(
                    f"All schedule providers failed. {self._last_error}"
                ) from fallback_exc
