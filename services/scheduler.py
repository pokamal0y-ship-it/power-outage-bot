"""Background APScheduler monitor for schedule polling and timed user reminders."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from loguru import logger

from db.repository import DatabaseRepository
from models import EmergencyAlert, time_str_to_minutes
from providers.base import ProviderError
from providers.emergency import LoeAccidentsClient, TelegramEmergencyDetector
from providers.fallback import FallbackScheduleManager
from services.diff import ScheduleDiffEngine
from services.notifications import NotificationService


@dataclass(slots=True)
class CheckSummary:
    """Summary returned by a schedule polling run (used by /force_check)."""

    success: bool
    source_name: str
    dates_fetched: list[str]
    notifications_sent: int
    checked_at: str = ""
    changes_detected: bool = False
    error: str | None = None


class ScheduleMonitorService:
    """Orchestrates periodic schedule polling, diff dispatch, and pre-outage reminders."""

    def __init__(
        self,
        fallback_manager: FallbackScheduleManager,
        repo: DatabaseRepository,
        notifications: NotificationService,
        *,
        tz: ZoneInfo,
        poll_interval_minutes: int = 5,
        check_timeout_seconds: float = 60.0,
        emergency_detector: TelegramEmergencyDetector | None = None,
        accidents_client: LoeAccidentsClient | None = None,
    ) -> None:
        self.fallback_manager = fallback_manager
        self.repo = repo
        self.notifications = notifications
        self.tz = tz
        self.poll_interval_minutes = poll_interval_minutes
        self.check_timeout_seconds = check_timeout_seconds
        self.emergency_detector = emergency_detector
        self.accidents_client = accidents_client
        self._scheduler = AsyncIOScheduler(timezone=tz)
        self._check_lock = asyncio.Lock()
        self._last_emergency_scan: datetime | None = None
        self._emergency_scan_interval = timedelta(minutes=4)

    @property
    def is_checking(self) -> bool:
        """Return True while a schedule poll is currently in progress."""
        return self._check_lock.locked()

    def start(self) -> None:
        """Register periodic jobs and start the AsyncIOScheduler."""
        self._scheduler.add_job(
            self.check_schedules,
            trigger="interval",
            minutes=self.poll_interval_minutes,
            id="poll_schedules",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        self._scheduler.add_job(
            self.check_reminders,
            trigger="interval",
            minutes=1,
            id="check_reminders",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        self._scheduler.start()
        logger.info(
            "ScheduleMonitorService started (poll every {} min, reminders every 1 min)",
            self.poll_interval_minutes,
        )

    def stop(self) -> None:
        """Stop the background scheduler cleanly."""
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
            logger.info("ScheduleMonitorService stopped")

    async def check_schedules(self) -> CheckSummary:
        """Fetch latest schedules, compute diffs against SQLite cache, and notify users."""
        async with self._check_lock:
            now = datetime.now(self.tz)
            checked_at = now.strftime("%H:%M:%S %d.%m.%Y")
            today_str = now.date().isoformat()
            tomorrow_str = (now.date() + timedelta(days=1)).isoformat()

            try:
                fetch_result = await asyncio.wait_for(
                    self.fallback_manager.fetch_schedules(now),
                    timeout=self.check_timeout_seconds,
                )
            except asyncio.TimeoutError:
                err_msg = f"Таймаут перевірки джерел ({int(self.check_timeout_seconds)} с)"
                logger.error("Schedule poll timed out after {}s", self.check_timeout_seconds)
                return CheckSummary(
                    success=False,
                    source_name=self.fallback_manager.get_health_status().active_source_name,
                    dates_fetched=[],
                    notifications_sent=0,
                    checked_at=checked_at,
                    error=err_msg,
                )
            except ProviderError as exc:
                logger.error("Schedule poll failed across all providers: {}", exc)
                return CheckSummary(
                    success=False,
                    source_name=self.fallback_manager.get_health_status().active_source_name,
                    dates_fetched=[],
                    notifications_sent=0,
                    checked_at=checked_at,
                    error=str(exc),
                )
            except Exception as exc:
                logger.exception("Unexpected error during schedule poll: {}", exc)
                return CheckSummary(
                    success=False,
                    source_name=self.fallback_manager.get_health_status().active_source_name,
                    dates_fetched=[],
                    notifications_sent=0,
                    checked_at=checked_at,
                    error=f"{type(exc).__name__}: {exc}",
                )

            approved_users = await self.repo.list_approved_users()
            sent_total = 0
            changes_detected = False

            for schedule_date, new_schedule in sorted(fetch_result.schedules.items()):
                old_schedule = await self.repo.get_schedule(schedule_date)

                if new_schedule.unverified_image_only:
                    # Never fabricate parsed intervals; send raw image and alert admins
                    await self.notifications.notify_admins_unverified_vision(new_schedule)
                    sent_total += await self.notifications.send_unverified_image_to_users(
                        new_schedule, approved_users, now
                    )
                    # Only overwrite cache if there is no already-verified schedule for that date
                    if old_schedule is None or old_schedule.unverified_image_only:
                        await self.repo.save_schedule(new_schedule)
                    continue

                if ScheduleDiffEngine.diff_all_groups(old_schedule, new_schedule):
                    changes_detected = True

                is_tomorrow = schedule_date == tomorrow_str
                is_relevant_day = schedule_date in (today_str, tomorrow_str)

                if is_relevant_day:
                    for user in approved_users:
                        tracked = user.tracked_groups
                        if not tracked:
                            continue
                        changed_diffs = []
                        for gid in tracked:
                            diff = ScheduleDiffEngine.diff_group(old_schedule, new_schedule, gid)
                            if diff.has_changes:
                                changed_diffs.append(diff)
                        if changed_diffs:
                            sent = await self.notifications.send_schedule_diffs_batched(
                                user,
                                changed_diffs,
                                new_schedule,
                                now,
                                is_tomorrow=is_tomorrow,
                            )
                            if sent:
                                sent_total += 1

                await self.repo.save_schedule(new_schedule)

            if (
                self._last_emergency_scan is None
                or (now - self._last_emergency_scan) >= self._emergency_scan_interval
            ):
                sent_total += await self._check_emergencies(approved_users, now)
                self._last_emergency_scan = now

            logger.info(
                "Schedule poll completed via {} | dates={} | changes={} | notifications_sent={}",
                fetch_result.source_name,
                sorted(fetch_result.schedules.keys()),
                changes_detected,
                sent_total,
            )
            return CheckSummary(
                success=True,
                source_name=fetch_result.source_name,
                dates_fetched=sorted(fetch_result.schedules.keys()),
                notifications_sent=sent_total,
                checked_at=checked_at,
                changes_detected=changes_detected,
            )

    async def _check_emergencies(self, approved_users: list, now: datetime) -> int:
        """Scan regional Telegram channels and local LOE accidents API for sudden outages."""
        sent_count = 0

        # 1. Regional sudden/emergency outages from Telegram channels
        if self.emergency_detector is not None:
            try:
                regional_alerts = await self.emergency_detector.scan_regional_alerts(now)
            except Exception as exc:
                logger.warning("Regional emergency scan error: {}", exc)
                regional_alerts = []

            for alert in regional_alerts:
                if alert.is_cancelled:
                    await self.repo.set_state("active_emergency_json", "")
                else:
                    await self.repo.set_state("active_emergency_json", alert.model_dump_json())

                for user in approved_users:
                    if await self.notifications.send_emergency_alert(user, alert, now):
                        sent_count += 1

        # 2. Address-level unplanned accidents from power-api.loe.lviv.ua/api/pw_accidents
        if self.accidents_client is not None:
            checked_cache: dict[tuple[int, int, str], list[EmergencyAlert]] = {}
            for user in approved_users:
                if not (user.city_id and user.street_id and user.building_name):
                    continue
                cache_key = (user.city_id, user.street_id, user.building_name.strip().lower())
                if cache_key not in checked_cache:
                    checked_cache[cache_key] = await self.accidents_client.fetch_address_accidents(
                        city_id=user.city_id,
                        street_id=user.street_id,
                        building_name=user.building_name,
                        address_label=user.address_text or user.building_name,
                        now=now,
                    )
                for accident_alert in checked_cache[cache_key]:
                    if await self.notifications.send_emergency_alert(user, accident_alert, now):
                        sent_count += 1

        return sent_count

    async def check_reminders(self) -> int:
        """Check upcoming outage alerts (15/30/60 min) and power-on transitions."""
        now = datetime.now(self.tz)
        today_str = now.date().isoformat()
        today_schedule = await self.repo.get_schedule(today_str)
        if today_schedule is None or today_schedule.unverified_image_only:
            return 0

        current_minutes = now.hour * 60 + now.minute
        approved_users = await self.repo.list_approved_users()
        sent_count = 0

        for user in approved_users:
            for gid in user.reminder_groups:
                intervals = today_schedule.get_group_intervals(gid)
                for interval in intervals:
                    start_m = time_str_to_minutes(interval.start)
                    end_m = time_str_to_minutes(interval.end)

                    # Upcoming outage reminder within a 2-minute trigger window
                    if user.notify_before_minutes > 0:
                        mins_until_start = start_m - current_minutes
                        if (
                            user.notify_before_minutes - 1
                            <= mins_until_start
                            <= user.notify_before_minutes
                        ):
                            sent = await self.notifications.send_upcoming_outage_reminder(
                                user,
                                today_schedule,
                                interval,
                                mins_until_start,
                                now,
                                group_id=gid,
                            )
                            if sent:
                                sent_count += 1

                    # Power restored notification right after interval end
                    if user.notify_power_on:
                        mins_since_end = current_minutes - end_m
                        if 0 <= mins_since_end <= 1:
                            sent = await self.notifications.send_power_on_notification(
                                user,
                                today_schedule,
                                interval,
                                now,
                                group_id=gid,
                            )
                            if sent:
                                sent_count += 1

        return sent_count
