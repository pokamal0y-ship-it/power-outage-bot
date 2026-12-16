"""Notification delivery service with quiet hours and restart-safe deduplication."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from loguru import logger

from bot.texts import (
    format_date_ua,
    format_diff_notification,
    format_emergency_alert_message,
    format_multi_diff_notification,
    format_source_line,
)
from db.repository import DatabaseRepository
from models import (
    DailySchedule,
    EmergencyAlert,
    EmergencyReasonCategory,
    OutageInterval,
    UserRecord,
    time_str_to_minutes,
)
from services.diff import GroupScheduleDiff


def is_in_quiet_hours(user: UserRecord, now: datetime) -> bool:
    """Return True if current local time falls inside the user's configured quiet window."""
    if not user.quiet_hours_enabled:
        return False
    try:
        start_m = time_str_to_minutes(user.quiet_start)
        end_m = time_str_to_minutes(user.quiet_end)
    except ValueError:
        return False

    current_m = now.hour * 60 + now.minute
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= current_m < end_m
    # Overnight quiet hours (e.g. 23:00 -> 07:00)
    return current_m >= start_m or current_m < end_m


def _original_image_keyboard(schedule_date: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🖼 Показати оригінал графіка",
                    callback_data=f"orig_img:{schedule_date}",
                )
            ]
        ]
    )


class NotificationService:
    """Delivers schedule alerts, reminders, admin alerts, and broadcasts via aiogram Bot."""

    def __init__(
        self,
        bot: Bot,
        repo: DatabaseRepository,
        admin_ids: list[int],
        *,
        address_emergency_cooldown_minutes: int = 60,
        regional_emergency_cooldown_minutes: int = 30,
    ) -> None:
        self.bot = bot
        self.repo = repo
        self.admin_ids = admin_ids
        self.address_emergency_cooldown = timedelta(minutes=address_emergency_cooldown_minutes)
        self.regional_emergency_cooldown = timedelta(minutes=regional_emergency_cooldown_minutes)

    async def notify_admins(self, text: str, *, reply_markup: InlineKeyboardMarkup | None = None) -> None:
        """Send an alert or management card to all configured administrators."""
        for admin_id in self.admin_ids:
            try:
                await self.bot.send_message(
                    chat_id=admin_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
            except TelegramAPIError as exc:
                logger.warning("Failed to send admin message to {}: {}", admin_id, exc)

    async def notify_admins_unverified_vision(self, schedule: DailySchedule) -> None:
        """Send low-confidence/invalid Vision image + raw JSON to admins for manual verification."""
        event_key = f"admin_unverified:{schedule.image_hash or schedule.date}"
        caption = (
            "⚠️ <b>Потрібна перевірка Vision API</b>\n"
            f"Дата: <b>{format_date_ua(schedule.date)}</b>\n"
            f"Джерело: <code>{escape(schedule.source_name)}</code>\n"
            f"Confidence: <b>{schedule.confidence:.2f}</b>\n"
            f"Примітки: {escape(schedule.notes or 'немає')}"
        )
        raw_json = schedule.raw_vision_json or "{}"
        json_snippet = raw_json[:3500]
        json_msg = f"<b>Сирий JSON від Vision API:</b>\n<pre>{escape(json_snippet)}</pre>"

        for admin_id in self.admin_ids:
            if await self.repo.was_notification_sent(event_key, admin_id):
                continue
            try:
                if schedule.image_path and Path(schedule.image_path).exists():
                    await self.bot.send_photo(
                        chat_id=admin_id,
                        photo=FSInputFile(schedule.image_path),
                        caption=caption[:1024],
                        parse_mode="HTML",
                    )
                else:
                    await self.bot.send_message(chat_id=admin_id, text=caption, parse_mode="HTML")
                await self.bot.send_message(chat_id=admin_id, text=json_msg, parse_mode="HTML")
                await self.repo.record_notification_sent(event_key, admin_id)
            except TelegramAPIError as exc:
                logger.warning("Failed to alert admin {} about unverified vision: {}", admin_id, exc)

    async def send_unverified_image_to_users(
        self,
        schedule: DailySchedule,
        users: list[UserRecord],
        now: datetime,
    ) -> int:
        """Send raw backup channel image to approved users instead of unverified parsed times."""
        if not schedule.image_path or not Path(schedule.image_path).exists():
            return 0

        event_key = f"unverified_img:{schedule.image_hash or schedule.date}"
        caption = (
            f"🖼 <b>Оновлення графіка на {format_date_ua(schedule.date)}</b>\n\n"
            "Графік взято з резервного Telegram-каналу, але система не змогла впевнено "
            "розпізнати таблицю автоматично. Щоб уникнути неточностей, надсилаємо оригінал зображення.\n\n"
            f"{format_source_line(schedule)}"
        )

        cache_key = schedule.image_hash or schedule.image_path
        cached_file_id = await self.repo.get_cached_file_id(cache_key)

        sent_count = 0
        for user in users:
            if is_in_quiet_hours(user, now):
                continue
            if await self.repo.was_notification_sent(event_key, user.user_id):
                continue
            try:
                photo_payload: str | FSInputFile = cached_file_id or FSInputFile(schedule.image_path)
                sent_msg = await self.bot.send_photo(
                    chat_id=user.user_id,
                    photo=photo_payload,
                    caption=caption[:1024],
                    parse_mode="HTML",
                )
                if not cached_file_id and sent_msg is not None and getattr(sent_msg, "photo", None):
                    cached_file_id = sent_msg.photo[-1].file_id
                    await self.repo.set_cached_file_id(cache_key, cached_file_id)
                await self.repo.record_notification_sent(event_key, user.user_id)
                sent_count += 1
            except TelegramAPIError as exc:
                logger.warning("Failed to send unverified image to user {}: {}", user.user_id, exc)
        return sent_count

    async def send_schedule_diff(
        self,
        user: UserRecord,
        diff: GroupScheduleDiff,
        schedule: DailySchedule,
        now: datetime,
        *,
        is_tomorrow: bool = False,
    ) -> bool:
        """Send a schedule update notification to a single user with restart-safe deduplication."""
        if is_in_quiet_hours(user, now):
            logger.debug("Skipping diff notification for user {} (quiet hours)", user.user_id)
            return False

        event_key = f"diff:{diff.date}:{diff.group_id}:{diff.fingerprint()}"
        if await self.repo.was_notification_sent(event_key, user.user_id):
            return False

        text = format_diff_notification(diff, schedule, is_tomorrow=is_tomorrow)
        markup = (
            _original_image_keyboard(schedule.date)
            if (schedule.image_path or schedule.image_url)
            else None
        )
        try:
            await self.bot.send_message(
                chat_id=user.user_id,
                text=text,
                parse_mode="HTML",
                reply_markup=markup,
            )
            await self.repo.record_notification_sent(event_key, user.user_id)
            return True
        except TelegramAPIError as exc:
            logger.warning("Failed to send schedule diff to user {}: {}", user.user_id, exc)
            return False

    async def send_schedule_diffs_batched(
        self,
        user: UserRecord,
        diffs: list[GroupScheduleDiff],
        schedule: DailySchedule,
        now: datetime,
        *,
        is_tomorrow: bool = False,
    ) -> bool:
        """Send one combined diff message covering all changed tracked groups for a user."""
        if not diffs:
            return False
        if len(diffs) == 1:
            return await self.send_schedule_diff(
                user, diffs[0], schedule, now, is_tomorrow=is_tomorrow
            )
        if is_in_quiet_hours(user, now):
            logger.debug("Skipping batched diff notification for user {} (quiet hours)", user.user_id)
            return False

        # Filter out any individual diffs already delivered earlier
        pending_diffs: list[GroupScheduleDiff] = []
        for diff in diffs:
            single_key = f"diff:{diff.date}:{diff.group_id}:{diff.fingerprint()}"
            if not await self.repo.was_notification_sent(single_key, user.user_id):
                pending_diffs.append(diff)
        if not pending_diffs:
            return False

        combined_fp = hashlib.sha256(
            "|".join(f"{d.group_id}:{d.fingerprint()}" for d in pending_diffs).encode("utf-8")
        ).hexdigest()[:20]
        batch_key = f"diff_batch:{schedule.date}:{combined_fp}"
        if await self.repo.was_notification_sent(batch_key, user.user_id):
            return False

        text = format_multi_diff_notification(
            pending_diffs,
            schedule,
            primary_group=user.group_id,
            is_tomorrow=is_tomorrow,
        )
        markup = (
            _original_image_keyboard(schedule.date)
            if (schedule.image_path or schedule.image_url)
            else None
        )
        try:
            await self.bot.send_message(
                chat_id=user.user_id,
                text=text,
                parse_mode="HTML",
                reply_markup=markup,
            )
            await self.repo.record_notification_sent(batch_key, user.user_id)
            for diff in pending_diffs:
                await self.repo.record_notification_sent(
                    f"diff:{diff.date}:{diff.group_id}:{diff.fingerprint()}",
                    user.user_id,
                )
            return True
        except TelegramAPIError as exc:
            logger.warning("Failed to send batched schedule diff to user {}: {}", user.user_id, exc)
            return False

    async def send_upcoming_outage_reminder(
        self,
        user: UserRecord,
        schedule: DailySchedule,
        interval: OutageInterval,
        minutes_left: int,
        now: datetime,
        *,
        group_id: str | None = None,
    ) -> bool:
        """Send reminder N minutes before an outage interval begins."""
        if is_in_quiet_hours(user, now):
            return False

        target_group = group_id or user.group_id or ""
        event_key = (
            f"remind_off:{schedule.date}:{target_group}:{interval.start}:"
            f"{user.notify_before_minutes}"
        )
        if await self.repo.was_notification_sent(event_key, user.user_id):
            return False

        status_label = (
            "можливе відключення" if interval.status == "possible" else "відключення світла"
        )
        text = (
            f"⏰ <b>Нагадування — Група {escape(target_group)}</b>\n\n"
            f"Через <b>~{minutes_left} хв</b> очікується {status_label}: "
            f"<b>{interval.format_range()}</b>.\n"
            "Встигніть зарядити пристрої та зберегти роботу."
        )
        try:
            await self.bot.send_message(chat_id=user.user_id, text=text, parse_mode="HTML")
            await self.repo.record_notification_sent(event_key, user.user_id)
            return True
        except TelegramAPIError as exc:
            logger.warning("Failed to send upcoming reminder to {}: {}", user.user_id, exc)
            return False

    async def send_power_on_notification(
        self,
        user: UserRecord,
        schedule: DailySchedule,
        interval: OutageInterval,
        now: datetime,
        *,
        group_id: str | None = None,
    ) -> bool:
        """Notify user when their scheduled outage interval ends."""
        if not user.notify_power_on or is_in_quiet_hours(user, now):
            return False

        target_group = group_id or user.group_id or ""
        event_key = f"power_on:{schedule.date}:{target_group}:{interval.end}"
        if await self.repo.was_notification_sent(event_key, user.user_id):
            return False

        text = (
            f"💡 <b>Світло має з'явитися — Група {escape(target_group)}</b>\n\n"
            f"За графіком інтервал відключення <b>{interval.format_range()}</b> завершився."
        )
        try:
            await self.bot.send_message(chat_id=user.user_id, text=text, parse_mode="HTML")
            await self.repo.record_notification_sent(event_key, user.user_id)
            return True
        except TelegramAPIError as exc:
            logger.warning("Failed to send power-on notification to {}: {}", user.user_id, exc)
            return False

    @staticmethod
    def _emergency_cooldown_key(user_id: int, alert: EmergencyAlert) -> str:
        if alert.scope == "address":
            addr_digest = hashlib.sha256(
                " ".join(alert.address_label.strip().lower().split()).encode("utf-8")
            ).hexdigest()[:12]
            return f"emg_cd:address:{user_id}:{addr_digest}"
        bucket = "cancel" if alert.is_cancelled else "active"
        return f"emg_cd:regional:{bucket}:{user_id}"

    @staticmethod
    def _normalize_dt(dt: datetime) -> datetime:
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc)
        return dt

    async def _is_in_emergency_cooldown(
        self,
        cooldown_key: str,
        now: datetime,
        cooldown: timedelta,
    ) -> bool:
        if cooldown <= timedelta(0):
            return False
        raw = await self.repo.get_state(cooldown_key)
        if not raw:
            return False
        try:
            last_sent = datetime.fromisoformat(raw)
        except ValueError:
            return False
        now_norm = self._normalize_dt(now)
        last_norm = self._normalize_dt(last_sent)
        if (now_norm.tzinfo is None) != (last_norm.tzinfo is None):
            now_norm = now_norm.replace(tzinfo=None)
            last_norm = last_norm.replace(tzinfo=None)
        elapsed = now_norm - last_norm
        return timedelta(0) <= elapsed < cooldown

    async def send_emergency_alert(
        self,
        user: UserRecord,
        alert: EmergencyAlert,
        now: datetime,
    ) -> bool:
        """Deliver an instant emergency/unplanned outage alert with deduplication and anti-flood cooldown."""
        is_critical = (
            not alert.is_cancelled
            and (
                (
                    alert.scope == "address"
                    and alert.reason_category != EmergencyReasonCategory.PLANNED_REPAIR
                )
                or alert.reason_category
                in (
                    EmergencyReasonCategory.MASS_ATTACK,
                    EmergencyReasonCategory.GRID_EMERGENCY,
                )
            )
        )
        if not is_critical and is_in_quiet_hours(user, now):
            return False

        event_key = f"emergency:{alert.alert_id}"
        if await self.repo.was_notification_sent(event_key, user.user_id):
            return False

        cooldown = (
            self.address_emergency_cooldown
            if alert.scope == "address"
            else self.regional_emergency_cooldown
        )
        cooldown_key = self._emergency_cooldown_key(user.user_id, alert)
        if await self._is_in_emergency_cooldown(cooldown_key, now, cooldown):
            logger.debug(
                "Skipping emergency alert {} for user {} (cooldown active: {})",
                alert.alert_id,
                user.user_id,
                cooldown_key,
            )
            return False

        text = format_emergency_alert_message(alert)
        try:
            await self.bot.send_message(chat_id=user.user_id, text=text, parse_mode="HTML")
            await self.repo.record_notification_sent(event_key, user.user_id)
            await self.repo.set_state(cooldown_key, self._normalize_dt(now).isoformat())
            if alert.scope == "regional" and alert.is_cancelled:
                await self.repo.set_state(f"emg_cd:regional:active:{user.user_id}", "")
            return True
        except TelegramAPIError as exc:
            logger.warning("Failed to send emergency alert to user {}: {}", user.user_id, exc)
            return False

    async def broadcast_to_approved(self, text: str) -> tuple[int, int]:
        """Broadcast an admin announcement to all approved users. Returns (delivered, failed)."""
        users = await self.repo.list_approved_users()
        delivered = 0
        failed = 0
        payload = f"📣 <b>Оголошення від адміністратора</b>\n\n{escape(text)}"
        for user in users:
            try:
                await self.bot.send_message(chat_id=user.user_id, text=payload, parse_mode="HTML")
                delivered += 1
            except TelegramAPIError as exc:
                logger.warning("Broadcast failed for user {}: {}", user.user_id, exc)
                failed += 1
        return delivered, failed
